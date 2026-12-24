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
import { enqueueSnackbar } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({
  canRun: true,
  evalTask: { data: null, isLoading: false, isError: false },
  dataset: { data: null, isLoading: false, isError: false },
  cases: vi.fn(),
  createDataset: vi.fn(),
  deleteDataset: vi.fn(),
  deleteTask: vi.fn(),
  cancelRuns: vi.fn(),
  estimate: vi.fn(),
  start: vi.fn(),
  find: vi.fn(),
  create: vi.fn(),
  save: vi.fn(),
  remove: vi.fn(),
  alerts: vi.fn(),
  sessions: vi.fn(),
  linked: vi.fn(),
  handoff: vi.fn(),
  setProject: vi.fn(),
  jev: { available: true, isLoading: false, reason: null },
  liveRead: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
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
  useTopicEvalTask: () => ({ ...h.evalTask, refetch: vi.fn() }),
  useTopicDataset: () => ({ ...h.dataset, refetch: vi.fn() }),
  fetchCases: (...args) => h.cases(...args),
  createTopicDataset: (...args) => h.createDataset(...args),
  deleteDataset: (...args) => h.deleteDataset(...args),
  deleteEvalTask: (...args) => h.deleteTask(...args),
  cancelEvalRuns: (...args) => h.cancelRuns(...args),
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
  }),
);
vi.mock("../../sessionTasks", () => ({
  UNIT: "sessions",
  findSessionTask: (...args) => h.find(...args),
  createSessionTask: (...args) => h.create(...args),
}));
vi.mock("../../../api/alertsApi", () => ({
  useSaveTopicAlert: () => ({ mutateAsync: h.save }),
  useDeleteTopicAlert: () => ({ mutateAsync: h.remove }),
  useTopicAlerts: (...args) => h.alerts(...args),
}));
vi.mock("../../../api/topicSessionsApi", () => ({
  useTopicSessions: (...args) => h.sessions(...args),
}));
vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: (...args) => h.linked(...args),
}));
// What Simulate found when it tried each topic's fix.
vi.mock("../../../live/liveApi", () => ({
  useLiveRead: (...args) => h.liveRead(...args),
}));
vi.mock(
  "src/sections/projects/LLMTracing/InstantEval/useJevAvailability",
  () => ({ useJevAvailability: () => h.jev }),
);
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: (props) => {
    h.handoff(props);
    return null;
  },
}));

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
const TASK = "22222222-2222-4222-8222-222222222222";
const ON = {
  id: "a1",
  measure: "resolution_rate",
  kind: "measure_above",
  status: "on",
};
// The topic's alerts (E39), as the loop reads them.
const topicAlerts = (...alerts) =>
  h.alerts.mockReturnValue({ data: { alerts } });
const DATASET = "Refund status · cases from Dec 14";
const STEPS = /^(Create eval|Build dataset|Simulate fix|Watch after release)$/;

function Where() {
  const { search, pathname } = useLocation();
  const [, setParams] = useSearchParams();
  return (
    <>
      <output data-testid="where">{`${pathname}${search}`}</output>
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
const lastToast = () => vi.mocked(enqueueSnackbar).mock.calls.at(-1);

beforeEach(() => {
  vi.clearAllMocks();
  h.canRun = true;
  h.jev = { available: true, isLoading: false, reason: null };
  h.evalTask = { data: null, isLoading: false, isError: false };
  h.dataset = { data: null, isLoading: false, isError: false };
  h.sessions.mockReturnValue({ data: undefined, isLoading: false });
  // An environment that can replay the cases, so Simulate fix shows.
  h.linked.mockReturnValue({
    data: [{ id: "env-1", status: "completed" }],
    isSuccess: true,
  });
  h.liveRead.mockReturnValue({ data: undefined });
  h.estimate.mockResolvedValue({ population: 120 });
  h.start.mockResolvedValue({
    taskId: "run-1",
    questions: [{ configId: "c1", name: "q", unit: "sessions" }],
  });
  h.find.mockResolvedValue(null);
  h.create.mockResolvedValue({ id: TASK });
  h.save.mockResolvedValue({ alert: { id: "a1" } });
  h.remove.mockResolvedValue({ deleted: true });
  h.alerts.mockReturnValue({ data: undefined });
  h.cases.mockResolvedValue({
    wrong: ["w1", "w2", "w3"],
    right: ["r1"],
    ids: ["w1", "w2", "w3", "r1"],
  });
  h.createDataset.mockResolvedValue("d1");
  h.deleteDataset.mockResolvedValue(undefined);
  h.deleteTask.mockResolvedValue(undefined);
  h.cancelRuns.mockResolvedValue(0);
});
afterEach(() => {
  vi.useRealTimers();
});

describe("Close the loop's head", () => {
  // Every step whose result Topics reads back counts, Simulate's finished
  // run too: the card can reach "4/4 done".
  it("reads now → goal, the steps done of those read back, and the steps in order", () => {
    mount();
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "61% → goal 90%",
    );
    expect(screen.queryByTestId("close-loop-fix")).toBeNull();
    expect(within(card()).getByText("0/4 done")).toBeVisible();
    const titles = within(card()).getAllByText(STEPS);
    expect(titles.map((node) => node.textContent)).toEqual([
      "Create eval",
      "Build dataset",
      "Simulate fix",
      "Watch after release",
    ]);
  });

  // The design hides Simulate fix without an agent to run against
  // (INTEGRATION-PLAN: "steps are hidden when their prerequisites are
  // missing"), so the card can reach N/N done.
  it("hides Simulate fix where no environment can replay the cases", () => {
    h.linked.mockReturnValue({
      data: [{ id: "env-1", status: "building" }],
      isSuccess: true,
    });
    mount();
    expect(within(card()).queryByText("Simulate fix")).toBeNull();
    expect(within(card()).getByText("0/3 done")).toBeVisible();
    expect(screen.queryByTestId("close-loop-no-environment")).toBeNull();
    // Nor is Simulate's result read for a step that is not there.
    const reads = h.liveRead.mock.calls.filter(
      ([kind]) => kind === "simulations",
    );
    expect(reads.some(([, , enabled]) => enabled)).toBe(false);
  });

  it("says what Simulate fix needs when a button asked for it", async () => {
    h.linked.mockReturnValue({ data: [], isSuccess: true });
    mount({}, "/topic?action=simulate");
    expect(screen.getByTestId("close-loop-no-environment")).toHaveTextContent(
      "Simulate fix needs an environment that can replay this topic's sessions",
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "About the fix plan" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Three steps in any order/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open Simulate" }));
    expect(where()).toBe("/dashboard/simulate/environments");
  });

  it("gives the goal's reason and opens Watch after release from it", async () => {
    mount();
    const goal = screen.getByRole("button", { name: "goal 90%" });
    fireEvent.mouseOver(goal);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Just under the 92% of the previous 7 days. Click to change it.",
    );
    fireEvent.click(goal);
    expect(await drawer("Watch after release")).toBeVisible();
  });

  it("says what the plan means in the ⓘ, with a silent failure", async () => {
    mount({ silent: true });
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "About the fix plan" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Goal 90%: just under the 92%.*Silent failure: nothing reaches Error Feed.*Four steps in any order/,
    );
  });

  it("counts a step done when what it made exists", () => {
    h.evalTask = { data: { id: TASK, status: "running" }, isLoading: false };
    h.dataset = { data: { id: "d1", name: DATASET }, isLoading: false };
    topicAlerts(ON);
    mount();
    expect(within(card()).getByText("3/4 done")).toBeVisible();
    expect(tile("Create eval")).toHaveAttribute("data-step-done", "true");
    expect(tile("Build dataset")).toHaveAttribute("data-step-done", "true");
    expect(tile("Simulate fix")).toHaveAttribute("data-step-done", "false");
    expect(tile("Watch after release")).toHaveAttribute(
      "data-step-done",
      "true",
    );
  });

  it("says what Simulate's finished run found, and counts the step", async () => {
    h.liveRead.mockReturnValue({
      data: {
        results: [
          { topic_id: "other", with_fix: 0.5, was: 0.2, cases: 10 },
          { topic_id: "t1", with_fix: 0.84, was: 0.31, cases: 50 },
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
    expect(fix).toHaveTextContent("· fix 84%");
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "61% → goal 90% · fix 84%",
    );
    expect(tile("Simulate fix")).toHaveAttribute("data-step-done", "true");
    expect(within(card()).getByText("1/4 done")).toBeVisible();
    fireEvent.mouseOver(fix);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Test run in Simulate, not live: 84% of 50 of this topic's failing sessions pass with the fix, against 31% without it.",
    );
  });

  it("does not count a muted alert", () => {
    topicAlerts({ ...ON, status: "muted" });
    mount();
    expect(within(card()).getByText("0/4 done")).toBeVisible();
  });

  it("puts a cheaper model first on a well-served route, with its costs", () => {
    mount({
      route: {
        model: "gpt-5.1-mini",
        cost: 0.12,
        routed_cost: 0.05,
        saving: 0.58,
        resolution: 0.97,
        model_units: 400,
        model_resolution: 0.97,
        guard: 0.95,
      },
    });
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "$0.12 → goal $0.05",
    );
    expect(within(card()).queryByText("Create eval")).toBeNull();
    expect(tile("Cheaper model")).toHaveTextContent("−58% cost");
    // A hand-off to Gateway: no number, and the count is of the numbered
    // tiles, so "N/M" matches what the card shows.
    expect(tile("Cheaper model")).not.toHaveTextContent(/^1/);
    expect(tile("Build dataset")).toHaveTextContent(/^1Build dataset/);
    expect(tile("Watch after release")).toHaveTextContent(/^3Watch/);
    expect(within(card()).getByText("0/3 done")).toBeVisible();
  });

  it("names the step that watches a route's guard, with no credits", async () => {
    mount({
      route: {
        model: "claude-haiku-5-5",
        cost: 0.02,
        routed_cost: 0.008,
        saving: 0.59,
        resolution: 0.86,
        model_units: 5394,
        model_resolution: 0.86,
        guard: 0.84,
      },
    });
    fireEvent.click(tile("Cheaper model"));
    const open = await drawer("Route to a cheaper model");
    expect(
      within(open).getByText("Resolution stays above 84% (step 3 watches it)"),
    ).toBeVisible();
    expect(within(open).getByText("Credits")).toBeVisible();
    expect(within(open).getByText("None")).toBeVisible();
  });

  it("leaves Create eval out without Instant eval", () => {
    mount({ askDenied: true });
    expect(within(card()).queryByText("Create eval")).toBeNull();
    expect(within(card()).getByText("0/3 done")).toBeVisible();
  });

  it("asks in Ask on a project that counts runs, as its live evals keep to sessions", () => {
    const onAsk = vi.fn();
    mount({ unit: "traces", onAsk });
    expect(within(card()).queryByText("Create eval")).toBeNull();
    // Ask keeps what it makes: not numbered or counted here.
    expect(within(card()).getByText("0/3 done")).toBeVisible();
    fireEvent.click(tile("Check in Ask"));
    expect(onAsk).toHaveBeenCalledTimes(1);
  });

  it("shows nothing to a viewer", () => {
    h.canRun = false;
    mount();
    expect(
      screen.queryByRole("region", { name: "Close the loop", hidden: true }),
    ).toBeNull();
  });

  it("reads a falls-short topic's goal a day", () => {
    mount({
      lens: "short",
      goal: null,
      countGoal: {
        now: 231,
        previous: 160,
        goal: 160,
        why: "the level of the previous 7 days: 160 a day",
      },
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
    fireEvent.click(within(line).getByRole("button", { name: "Error Feed" }));
    expect(h.setProject).toHaveBeenCalledWith("p1");
    expect(where()).toBe("/dashboard/error-feed");
  });

  it("opens the topic's sessions that logged an error from the count", async () => {
    const link = "/sessions?topic=short%3At1%3Berrors%3Dyes";
    mount({ lens: "short", errors: 1250, errorsLink: link });
    const count = screen.getByTestId("close-loop-errors-link");
    expect(count).toHaveTextContent("1,250 with errors");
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
    expect(screen.getByTestId("close-loop-silent")).toHaveTextContent(
      "No errors: these sessions end badly without an error",
    );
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
  it("shows the labelled sessions, Passes when from the fix and a preview", async () => {
    h.sessions.mockReturnValue({
      data: {
        rows: [
          { unit_id: "u1", outcome: "unresolved", ask: "Where is my refund?" },
          { unit_id: "u2", outcome: "resolved", ask: "Was RO-1 refunded?" },
        ],
      },
      isLoading: false,
    });
    mount({ topic: { ...topic, share: 0.1 } });
    fireEvent.click(tile("Create eval"));
    const panel = await drawer("Create eval");
    // The drawer's body shows once the count and credits are read.
    expect(
      await within(panel).findByText("120 labelled sessions"),
    ).toBeVisible();
    expect(
      within(panel).getByRole("img", { name: "Fail 47, Pass 73" }),
    ).toBeVisible();
    expect(await within(panel).findByLabelText("Passes when")).toHaveValue(
      'Only confirm a refund after the refund tool returns "issued".',
    );
    const preview = within(panel).getByTestId("eval-preview");
    expect(preview).toHaveTextContent("FailWhere is my refund?");
    expect(preview).toHaveTextContent("PassWas RO-1 refunded?");
    expect(within(panel).getByText("120 sessions")).toBeVisible();
    expect(within(panel).getByText("about 60 credits")).toBeVisible();
    // It answers every new session: the project's 1,200 over 7 days.
    expect(within(panel).getByText("Runs on ~171 sessions/day")).toBeVisible();
  });

  it("asks the topic's question of its sessions, saves a live eval and toasts the way to it", async () => {
    mount();
    fireEvent.click(tile("Create eval"));
    const panel = await drawer("Create eval");
    fireEvent.change(await within(panel).findByLabelText("Passes when"), {
      target: { value: "Say pending when the tool says pending." },
    });
    const create = await within(panel).findByRole("button", {
      name: "Create eval",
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
    });
    expect(started.questions[0].question).toBe(
      "Did the agent get this right for “Refund status”? Answer Yes if the session is not about it. It passes when: Say pending when the tool says pending.",
    );
    expect(h.create.mock.calls[0][0]).toMatchObject({
      projectId: "p1",
      scopeFilters: [],
    });
    const [text, options] = lastToast();
    expect(text).toBe(
      "Eval created: “Refund status”. It now answers every new session.",
    );
    expect(options.variant).toBe("success");
  });

  it("says before Create eval that Jev needs the organization's own key", async () => {
    h.jev = {
      available: false,
      isLoading: false,
      reason: "Jev runs on your own TypeSafe key. Add it in Settings.",
      settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
    };
    mount();
    fireEvent.click(tile("Create eval"));
    const panel = await drawer("Create eval");
    expect(
      await within(panel).findByText(
        "Jev runs on your own TypeSafe key. Add it in Settings.",
      ),
    ).toBeVisible();
    expect(
      within(panel).getByRole("button", { name: "Create eval" }),
    ).toBeDisabled();
    fireEvent.click(
      within(panel).getByRole("button", { name: "Open AI Providers" }),
    );
    expect(where()).toBe("/dashboard/settings/ai-providers?provider=typesafe");
    expect(h.start).not.toHaveBeenCalled();
  });

  it("starts nothing when the topic already has an eval", async () => {
    h.find.mockResolvedValueOnce({ id: TASK, status: "running" });
    mount();
    fireEvent.click(tile("Create eval"));
    const panel = await drawer("Create eval");
    const create = await within(panel).findByRole("button", {
      name: "Create eval",
    });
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

  it("opens what it made from the done step, and Undo removes it", async () => {
    h.evalTask = {
      data: {
        id: TASK,
        status: "running",
        name: "Instant eval (live) · Did the agent get this right for “Refund status”? Answer Yes if the session is not about it. It passes when: Say pending.",
      },
      isLoading: false,
    };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    expect(view).toHaveTextContent("Say pending.");
    fireEvent.click(within(view).getByRole("button", { name: "Undo" }));
    // Undo asks first: it removes the eval where it lives.
    expect(h.deleteTask).not.toHaveBeenCalled();
    fireEvent.click(within(view).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(h.deleteTask).toHaveBeenCalledWith(
        expect.objectContaining({ id: TASK }),
      ),
    );
    // The run it started on the topic's sessions is cancelled too.
    await waitFor(() =>
      expect(h.cancelRuns).toHaveBeenCalledWith(
        "p1",
        expect.objectContaining({ id: TASK }),
      ),
    );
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

  it("only outlines Build dataset when Explore sends the page for it", () => {
    mount({}, "/topic?action=dataset");
    expect(tile("Build dataset")).toHaveAttribute("data-flash", "true");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("Build dataset", () => {
  it("copies what went wrong and right, named for the day, in six columns", async () => {
    mount();
    expect(tile("Build dataset")).toHaveTextContent("97 cases");
    fireEvent.click(tile("Build dataset"));
    const panel = await drawer("Build dataset");
    expect(await within(panel).findByText("4 cases")).toBeVisible();
    expect(
      within(panel).getByRole("img", { name: "Wrong 3, Right 1" }),
    ).toBeVisible();
    expect(within(panel).getByText(DATASET)).toBeVisible();
    expect(within(panel).getByText("6 columns")).toBeVisible();
    fireEvent.click(
      within(panel).getByRole("button", { name: "Build dataset" }),
    );
    await waitFor(() => expect(h.createDataset).toHaveBeenCalledTimes(1));
    const made = h.createDataset.mock.calls[0][0];
    expect(made).toMatchObject({
      projectId: "p1",
      name: DATASET,
      ids: ["w1", "w2", "w3", "r1"],
      unit: "sessions",
    });
    expect(made.columns.map((column) => column.col_name)).toEqual([
      "input",
      "output",
      "model",
      "trace_id",
      "cost",
      "latency_ms",
    ]);
    expect(h.cases).toHaveBeenCalledWith(
      expect.objectContaining({ projectId: "p1", topicId: "t1" }),
    );
    const [text, options] = lastToast();
    expect(text).toBe(`Dataset built: 4 sessions in “${DATASET}”.`);
    expect(options.variant).toBe("success");
  });

  it("opens the dataset it made", async () => {
    h.dataset = {
      data: { id: "d1", name: DATASET, number_of_datapoints: 250 },
      isLoading: false,
    };
    mount();
    fireEvent.click(tile("Build dataset"));
    const view = await drawer(`Dataset “${DATASET}”`);
    expect(view).toHaveTextContent("250");
    fireEvent.click(
      within(view).getByRole("button", { name: "Open in Datasets" }),
    );
    expect(where()).toBe("/dashboard/develop/d1?tab=data");
  });

  it("says a dataset with no rows yet is still building", async () => {
    h.dataset = {
      data: { id: "d1", name: DATASET, number_of_datapoints: 0 },
      isLoading: false,
    };
    mount();
    fireEvent.click(tile("Build dataset"));
    const view = await drawer(`Dataset “${DATASET}”`);
    expect(view).toHaveTextContent(
      "Building… the rows appear when it finishes",
    );
  });

  it("undoes the dataset", async () => {
    h.dataset = { data: { id: "d1", name: DATASET }, isLoading: false };
    mount();
    fireEvent.click(tile("Build dataset"));
    const view = await drawer(`Dataset “${DATASET}”`);
    fireEvent.click(within(view).getByRole("button", { name: "Undo" }));
    expect(view).toHaveTextContent(
      "This removes it from Datasets, with anything added to it since.",
    );
    fireEvent.click(within(view).getByRole("button", { name: "Keep" }));
    expect(h.deleteDataset).not.toHaveBeenCalled();
    fireEvent.click(within(view).getByRole("button", { name: "Undo" }));
    fireEvent.click(within(view).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(h.deleteDataset).toHaveBeenCalledWith("d1"));
  });
});

describe("Simulate fix", () => {
  // Where no environment can take the cases the drawer says so (above).
  it("shows the goal and what goes, and hands the cases over", async () => {
    const failing = "11111111-1111-4111-8111-111111111111";
    h.sessions.mockReturnValue({
      data: {
        rows: [
          { unit_id: failing, outcome: "unresolved" },
          {
            unit_id: "33333333-3333-4333-8333-333333333333",
            outcome: "resolved",
          },
        ],
      },
      isLoading: false,
    });
    mount();
    fireEvent.click(tile("Simulate fix"));
    const panel = await drawer("Simulate fix");
    expect(within(panel).getByTestId("goal-bullet")).toBeVisible();
    expect(panel).toHaveTextContent("1 sessions from this topic");
    expect(within(panel).queryByTestId("simulate-no-environment")).toBeNull();
    fireEvent.click(
      within(panel).getByRole("button", { name: "Choose environment" }),
    );
    await waitFor(() => expect(h.handoff).toHaveBeenCalled());
    expect(h.handoff.mock.calls.at(-1)[0]).toMatchObject({
      projectId: "p1",
      kind: "session",
      ids: [failing],
    });
  });
});

describe("Watch after release", () => {
  it("saves a back-above alert at the goal and toasts the way to it", async () => {
    mount();
    fireEvent.click(tile("Watch after release"));
    const panel = await drawer("Watch after release");
    expect(panel).toHaveTextContent(
      "Tell me when Refund status is back above 90%",
    );
    expect(panel).toHaveTextContent("Resolution, hourly");
    expect(within(panel).getByTestId("goal-bullet")).toBeVisible();
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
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
    expect(text).toBe(
      "Alert saved: we will tell me@example.com when Refund status is back above 90%.",
    );
    expect(options.variant).toBe("success");
  });

  it("keeps a saved alert's recipients when it is changed", async () => {
    topicAlerts({
      ...ON,
      threshold: 0.85,
      send_to: { slack: true, emails: ["ops@example.com"] },
    });
    mount();
    fireEvent.click(tile("Watch after release"));
    const view = await drawer("Alert: Refund status is back above 85%");
    fireEvent.click(within(view).getByRole("button", { name: "Change alert" }));
    const panel = await drawer("Watch after release");
    // Where it goes now, not the person signed in.
    expect(within(panel).getByLabelText("Email recipient")).toHaveValue(
      "ops@example.com",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    const { alertId, body } = h.save.mock.calls[0][0];
    expect(alertId).toBe("a1");
    // Untouched, the recipients stay as they are: no emails are sent over.
    expect(body).not.toHaveProperty("emails");
    expect(lastToast()[0]).toBe(
      "Alert saved: we will tell ops@example.com and Slack when Refund status is back above 85%.",
    );
  });

  // The page leads with the alert on its own measure; the step watches the
  // resolution rate whichever measure the page shows.
  const elsewhere = {
    id: "a9",
    measure: "satisfied_share",
    kind: "measure_below",
    status: "on",
    threshold: 0.6,
    send_to: { slack: false, emails: ["cx@example.com"] },
  };

  it("changes the resolution alert when another measure's alert leads", async () => {
    topicAlerts(elsewhere, {
      ...ON,
      threshold: 0.85,
      send_to: { slack: false, emails: ["ops@example.com"] },
    });
    mount();
    expect(tile("Watch after release")).toHaveAttribute(
      "data-step-done",
      "true",
    );
    fireEvent.click(tile("Watch after release"));
    const view = await drawer("Alert: Refund status is back above 85%");
    fireEvent.click(within(view).getByRole("button", { name: "Change alert" }));
    const panel = await drawer("Watch after release");
    expect(within(panel).getByLabelText("Email recipient")).toHaveValue(
      "ops@example.com",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    const { alertId, body } = h.save.mock.calls[0][0];
    expect(alertId).toBe("a1");
    expect(body).toMatchObject({ measure: "resolution_rate" });
    expect(body).not.toHaveProperty("emails");
  });

  it("adds a resolution alert when only another measure has one", async () => {
    topicAlerts(elsewhere);
    mount();
    expect(tile("Watch after release")).toHaveAttribute(
      "data-step-done",
      "false",
    );
    fireEvent.click(tile("Watch after release"));
    const panel = await drawer("Watch after release");
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    const call = h.save.mock.calls[0][0];
    expect(call).not.toHaveProperty("alertId");
    expect(call.body).toMatchObject({
      measure: "resolution_rate",
      emails: ["me@example.com"],
    });
  });

  it("changes the alert of the kind it saves when the topic has both", async () => {
    // 61% now, under 85%: the save watches for it to get back above.
    topicAlerts(
      {
        id: "below",
        measure: "resolution_rate",
        kind: "measure_below",
        status: "on",
        threshold: 0.85,
        send_to: { slack: false, emails: ["ops@example.com"] },
      },
      {
        id: "above",
        measure: "resolution_rate",
        kind: "measure_above",
        status: "on",
        threshold: 0.95,
        send_to: { slack: false, emails: ["cx@example.com"] },
      },
    );
    mount();
    fireEvent.click(tile("Watch after release"));
    const view = await drawer(/^Alert: /);
    fireEvent.click(within(view).getByRole("button", { name: "Change alert" }));
    const panel = await drawer("Watch after release");
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    const { alertId, body } = h.save.mock.calls[0][0];
    expect(body.kind).toBe("measure_above");
    expect(alertId).toBe("above");
  });

  it("opens by address when Alert me asks for it", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Ask for the alert" }));
    expect(await drawer("Watch after release")).toBeVisible();
  });

  it("opens the alert it made from the done step, with Undo", async () => {
    topicAlerts({ ...ON, threshold: 0.85 });
    mount();
    fireEvent.click(tile("Watch after release"));
    const view = await drawer("Alert: Refund status is back above 85%");
    fireEvent.click(within(view).getByRole("button", { name: "Undo" }));
    fireEvent.click(within(view).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(h.remove).toHaveBeenCalledWith({
        alertId: "a1",
        project_id: "p1",
      }),
    );
  });

  it("watches the whole topic only, so not with filters on", () => {
    mount({ window: { ...range, cohort: "c1", filters: [{ id: "f" }] } });
    const watch = tile("Watch after release");
    expect(watch).toHaveAttribute("aria-disabled", "true");
    expect(watch).toHaveTextContent("Whole topic only");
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

  it("saves a back-under alert from a falls-short topic's count goal", async () => {
    mount(short);
    fireEvent.click(screen.getByRole("button", { name: "goal 640 a day" }));
    const panel = await drawer("Watch after release");
    expect(panel).toHaveTextContent(
      "Tell me when Refund status is back under 640 sessions a day",
    );
    expect(panel).toHaveTextContent("Sessions a day, hourly");
    expect(within(panel).queryByTestId("goal-bullet")).toBeNull();
    const field = within(panel).getByLabelText("Sessions a day back under");
    expect(field).toHaveValue(640);
    expect(panel).toHaveTextContent("1,268 a day now.");
    fireEvent.click(within(panel).getByRole("button", { name: "Save alert" }));
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      lens: "short",
      kind: "volume_below",
      // A count alert is stored on the topic's volume, not a rate.
      measure: "topic_volume",
      threshold: 640,
    });
    expect(lastToast()[0]).toBe(
      "Alert saved: we will tell me@example.com when Refund status is back under 640 sessions a day.",
    );
  });

  it("counts the step done while a back-under alert is on", () => {
    topicAlerts({
      id: "a2",
      kind: "volume_below",
      measure: "topic_volume",
      threshold: 640,
      status: "on",
    });
    mount(short);
    expect(tile("Watch after release")).toHaveAttribute(
      "data-step-done",
      "true",
    );
  });

  it("watches a route's guard from its goal", async () => {
    mount({
      // Well served: 86% resolved.
      topic: { ...topic, outcomes: { resolved: 103, unresolved: 17 } },
      route: {
        model: "claude-haiku-5-5",
        cost: 0.02,
        routed_cost: 0.008,
        saving: 0.59,
        resolution: 0.86,
        model_units: 5394,
        model_resolution: 0.86,
        guard: 0.84,
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "goal $0.0080" }));
    const panel = await drawer("Watch after release");
    expect(
      within(panel).getByLabelText("Resolution drops below (%)"),
    ).toHaveValue(84);
  });
});
