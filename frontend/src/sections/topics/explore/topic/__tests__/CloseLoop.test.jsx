import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";

const state = vi.hoisted(() => ({
  canRun: true,
  tasks: [],
  configs: [],
  failStart: null,
  failCreate: null,
  failList: null,
  estimate: null,
  // The status of a matching live task the create hands back, if any.
  matched: null,
}));
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: http.get, post: http.post },
  readQuery: vi.fn(),
  endpoints: {
    project: {
      getEvalTaskList: () => "/tasks",
      getEvalTaskConfig: () => "/configs",
      createEvalTaskConfig: () => "/config",
      createEvalTask: () => "/task",
      instantEvalEstimate: () => "/estimate",
      instantEvalStart: () => "/start",
    },
    develop: { eval: { createEvalTemplateV2: "/template" } },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canRun,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "user-1" } }),
}));
vi.mock("../../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
  useTopicsOverview: () => null,
}));

import { enqueueSnackbar } from "notistack";
import CloseLoop from "../CloseLoop";
import { evalQuestion, liveTaskName } from "../closeLoopApi";
import {
  categoryResolution,
  sampleOf,
  sampleText,
  topicsOverview,
} from "../../topicsFromInsights";
import { formatPercent } from "src/sections/projects/Insights/insightsFormat";

const run = runFixture.result;
const config = configsFixture.result.configs.find(
  (c) => c.id === run.config_id,
);
const TOPIC = "a55e9078defc";
const topic = run.result.categories.find((c) => c.id === TOPIC);
const QUESTION = evalQuestion(topic.name);
const LIVE_NAME = liveTaskName(QUESTION);
const SAMPLE = sampleOf(config, run);
const LABEL = sampleText(SAMPLE);
const VALUE = formatPercent(categoryResolution(topic));
// Below the project average (0 of 26 resolved), so it has a goal.
const below = run.result.categories.find((c) => c.id === "3ffe0720fc9b");
const BELOW_VALUE = formatPercent(categoryResolution(below));
const GOAL = formatPercent(
  topicsOverview("short", config, run).totals.measure.value,
);
const TASK_ID = "22222222-2222-4222-8222-222222222222";
const theme = createTheme({ palette: palette("light"), typography });

const ok = (result) => ({ data: { status: true, result } });

// 4,210 sessions in scope; a start reads the default sample of 1,000 at
// half a credit an answer.
const ESTIMATE = {
  population: 4210,
  default_sample_size: 1000,
  choices: [
    { sample_size: 1000, rows_to_read: 1000, seconds_estimate: 120 },
    { sample_size: null, rows_to_read: 4210, seconds_estimate: 400 },
  ],
  credits_per_answer: 0.5,
  credit_check: { credits_left: 100000, blocked: false },
  confirm_rows: 500,
  max_rows: 5000,
};

// A row of list_eval_tasks as the backend serializes it.
const liveRow = (overrides = {}) => ({
  id: TASK_ID,
  name: LIVE_NAME,
  status: "running",
  run_type: "continuous",
  row_type: "sessions",
  filters_applied: {},
  evals_applied: [QUESTION],
  sampling_rate: 100,
  ...overrides,
});

// A small server: the task list filters by part of a name, as the backend
// does; created configs and tasks are listed from then on.
function serve() {
  http.get.mockImplementation((url, { params } = {}) => {
    if (url === "/tasks") {
      if (state.failList) return Promise.reject(state.failList);
      const part = String(params?.name || "").toLowerCase();
      const table = state.tasks.filter((task) =>
        task.name.toLowerCase().includes(part),
      );
      return Promise.resolve(
        ok({ metadata: { total_rows: table.length }, table }),
      );
    }
    if (url === "/configs") return Promise.resolve(ok(state.configs));
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });
  http.post.mockImplementation((url, body) => {
    if (url === "/estimate") return Promise.resolve(ok(state.estimate));
    if (url === "/template") return Promise.resolve(ok({ id: "tpl-1" }));
    if (url === "/config") {
      state.configs = [{ id: "cfg-1", name: body.name }, ...state.configs];
      return Promise.resolve(ok({ id: "cfg-1" }));
    }
    if (url === "/start") {
      if (state.failStart) return Promise.reject(state.failStart);
      return Promise.resolve(
        ok({ task_id: "run-1", rows_requested: 1000, is_sample: true }),
      );
    }
    if (url === "/task") {
      if (state.failCreate) return Promise.reject(state.failCreate);
      state.tasks.push(
        liveRow({
          name: body.name,
          row_type: body.row_type,
          run_type: body.run_type,
          evals_applied: ["cfg-1"],
          ...(state.matched ? { status: state.matched } : {}),
        }),
      );
      // A matching task saved by another start is handed back, not saved.
      return Promise.resolve(
        ok(
          state.matched
            ? { id: TASK_ID, matched_status: state.matched }
            : { id: TASK_ID },
        ),
      );
    }
    return Promise.reject(new Error(`unexpected POST ${url}`));
  });
}

function LocationProbe() {
  const { pathname } = useLocation();
  return <output data-testid="location">{pathname}</output>;
}

const renderCard = ({
  askDenied = false,
  ofRun = run,
  ofTopic = topic,
} = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/topic"]}>
          <Routes>
            <Route
              path="/topic"
              element={
                <CloseLoop
                  projectId="p1"
                  lensId="short"
                  topic={ofTopic}
                  config={config}
                  run={ofRun}
                  sample={SAMPLE}
                  askDenied={askDenied}
                />
              }
            />
            <Route path="*" element={<div>left the topic</div>} />
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const evalTile = () => screen.getByRole("button", { name: /Create eval/ });
const posts = (url) => http.post.mock.calls.filter(([u]) => u === url);

async function openDrawer() {
  await waitFor(() =>
    expect(evalTile()).toHaveTextContent("Every new session"),
  );
  fireEvent.click(evalTile());
  return screen.findByRole("presentation");
}

beforeEach(() => {
  vi.clearAllMocks();
  state.canRun = true;
  state.tasks = [];
  state.configs = [];
  state.failStart = null;
  state.failCreate = null;
  state.failList = null;
  state.estimate = ESTIMATE;
  state.matched = null;
  serve();
});

describe("CloseLoop", () => {
  it("heads the card with the topic's resolution and the project average as the goal", async () => {
    // A topic below the project average (31 of 73 resolved) aims for it.
    renderCard({ ofTopic: below });
    expect(
      screen.getByRole("heading", { name: "Close the loop" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("0/4 done")).toBeInTheDocument();
    expect(screen.getByText(`${BELOW_VALUE} →`)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: `goal ${GOAL}` }),
    ).toBeInTheDocument();
  });

  it("shows no goal for a topic at or above the project average", () => {
    // This fixture's topic (16 of 30 resolved) is above it.
    renderCard();
    expect(screen.getByText(VALUE)).toBeInTheDocument();
    expect(screen.queryByText(/goal/)).toBeNull();
    expect(screen.queryByText(/→/)).toBeNull();
    expect(screen.queryByLabelText("Why this goal")).toBeNull();
  });

  it("gives the goal's reason in its tooltip", () => {
    renderCard({ ofTopic: below });
    expect(screen.getByLabelText("Why this goal")).toHaveAttribute(
      "title",
      "Goal: this project's average resolution in the sample.",
    );
  });

  it("focuses the Watch step when the goal is clicked", () => {
    renderCard({ ofTopic: below });
    fireEvent.click(screen.getByRole("button", { name: `goal ${GOAL}` }));
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: /Watch after release/ }),
    );
  });

  it("lists four steps; the three not built yet are marked, not hidden", async () => {
    renderCard();
    await waitFor(() =>
      expect(evalTile()).toHaveTextContent("Every new session"),
    );
    ["Build dataset", "Simulate fix", "Watch after release"].forEach((name) => {
      const tile = screen.getByRole("button", { name: new RegExp(name) });
      expect(tile).toHaveAttribute("aria-disabled", "true");
      expect(tile).toHaveAttribute("title", "Not available yet.");
    });
  });

  it("reads the step's state back from the task list by the live task's name", async () => {
    state.tasks = [liveRow()];
    renderCard();
    expect(await screen.findByText("1/4 done")).toBeInTheDocument();
    expect(evalTile()).toHaveTextContent("Done");
    const [, { params }] = http.get.mock.calls.find(([u]) => u === "/tasks");
    expect(params).toEqual({
      project_id: "p1",
      name: LIVE_NAME,
      page_number: 0,
      page_size: 50,
    });
    fireEvent.click(evalTile());
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/tasks/${TASK_ID}`,
    );
  });

  it.each([
    ["deleted", liveRow({ status: "deleted" })],
    ["failed", liveRow({ status: "failed" })],
    ["per trace", liveRow({ row_type: "traces" })],
    ["run once", liveRow({ run_type: "historical" })],
    ["named longer", liveRow({ name: `${LIVE_NAME} (2)` })],
  ])("keeps the step undone for a %s task", async (_, row) => {
    state.tasks = [row];
    renderCard();
    await waitFor(() =>
      expect(evalTile()).toHaveTextContent("Every new session"),
    );
    expect(screen.getByText("0/4 done")).toBeInTheDocument();
  });

  it("matches the live task's name whatever its casing", async () => {
    state.tasks = [liveRow({ name: LIVE_NAME.toUpperCase() })];
    renderCard();
    expect(await screen.findByText("1/4 done")).toBeInTheDocument();
  });

  it("says when the step couldn't be checked, and checks again on click", async () => {
    state.failList = new Error("down");
    renderCard();
    // The list is read once more before the step says so.
    await waitFor(
      () => expect(evalTile()).toHaveTextContent("Couldn't check"),
      { timeout: 4000 },
    );
    state.failList = null;
    state.tasks = [liveRow()];
    fireEvent.click(evalTile());
    expect(await screen.findByText("1/4 done")).toBeInTheDocument();
  });

  it.each([
    ["a Viewer", { canRun: false }, {}],
    ["no Instant eval", { canRun: true }, { askDenied: true }],
  ])("hides the steps for %s, keeping the numbers", (_, who, props) => {
    state.canRun = who.canRun;
    renderCard({ ...props, ofTopic: below });
    expect(
      screen.getByRole("heading", { name: "Close the loop" }),
    ).toBeInTheDocument();
    expect(screen.getByText(`goal ${GOAL}`)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `goal ${GOAL}` })).toBeNull();
    expect(screen.queryByText(/\/4 done/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Create eval/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Watch after release/ }),
    ).toBeNull();
    expect(http.get).not.toHaveBeenCalled();
  });

  it("can't start over a fixed set of sessions", async () => {
    renderCard({ ofRun: { ...run, scope: { preset: "fixed", label: "x" } } });
    await waitFor(() =>
      expect(evalTile()).toHaveAttribute(
        "title",
        "Needs a report over a date range.",
      ),
    );
    expect(evalTile()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(evalTile());
    expect(screen.queryByRole("presentation")).toBeNull();
  });

  describe("Create eval drawer", () => {
    it("lists what is created, with the server's counts and credits and the sample label", async () => {
      renderCard();
      const drawer = await openDrawer();
      expect(
        within(drawer).getByRole("heading", { name: "Create eval" }),
      ).toBeInTheDocument();
      expect(within(drawer).getByText(topic.name)).toBeInTheDocument();
      expect(
        within(drawer).getByRole("link", { name: LABEL }),
      ).toBeInTheDocument();
      // The rows show once the server's estimate is read.
      expect(
        await within(drawer).findByText("1,000 of 4,210 sessions"),
      ).toBeInTheDocument();
      expect(within(drawer).getByText(QUESTION)).toBeInTheDocument();
      expect(within(drawer).getByText("about 500 credits")).toBeInTheDocument();
      expect(
        within(drawer).getByText("Every new session · 0.5 credits each"),
      ).toBeInTheDocument();
      expect(
        within(drawer).getByRole("button", { name: "Create eval" }),
      ).toBeEnabled();
      const [, estimate] = posts("/estimate")[0];
      expect(estimate).toMatchObject({
        project_id: "p1",
        unit: "sessions",
        date_preset: "7D",
      });
    });

    it("says where answers aren't billed", async () => {
      state.estimate = {
        ...ESTIMATE,
        credits_per_answer: undefined,
        credit_check: {},
      };
      renderCard();
      const drawer = await openDrawer();
      expect(await within(drawer).findByText("Not billed")).toBeInTheDocument();
      expect(within(drawer).getByText("Every new session")).toBeInTheDocument();
    });

    it("holds the create back when the credits left don't cover the run", async () => {
      state.estimate = {
        ...ESTIMATE,
        credit_check: { credits_left: 10, blocked: false },
      };
      renderCard();
      const drawer = await openDrawer();
      expect(
        await within(drawer).findByText(
          "Not enough credits left for this run.",
        ),
      ).toBeInTheDocument();
      expect(
        within(drawer).getByRole("button", { name: "Create eval" }),
      ).toBeDisabled();
    });

    it("keeps the sample label while the count loads and when it fails", async () => {
      state.estimate = null;
      http.post.mockImplementation((url) =>
        url === "/estimate"
          ? Promise.reject({ statusCode: 500 })
          : Promise.reject(new Error(`unexpected POST ${url}`)),
      );
      renderCard();
      const drawer = await openDrawer();
      expect(
        within(drawer).getByRole("link", { name: LABEL }),
      ).toBeInTheDocument();
      expect(
        await within(drawer).findByText(
          "The count and credits couldn't be read.",
          {},
          { timeout: 4000 },
        ),
      ).toBeInTheDocument();
      expect(
        within(drawer).getByRole("button", { name: "Create eval" }),
      ).toBeDisabled();
    });

    it("asks the report's sessions, keeps answering new ones, and reads the step back as done", async () => {
      renderCard();
      const drawer = await openDrawer();
      await within(drawer).findByText("1,000 of 4,210 sessions");
      await act(async () => {
        fireEvent.click(
          within(drawer).getByRole("button", { name: "Create eval" }),
        );
      });
      const [[, start]] = posts("/start");
      expect(start).toMatchObject({
        project_id: "p1",
        unit: "sessions",
        config_ids: ["cfg-1"],
        sample_size: 1000,
        confirm: true,
        confirmed_rows: 1000,
        date_preset: "7D",
      });
      const [[, saved]] = posts("/config");
      expect(saved.config.instant_eval).toMatchObject({
        question: QUESTION,
        answer_type: "yes_no",
        unit: "sessions",
      });
      const [[, task]] = posts("/task");
      // The readback finds the task by the name the create gives it.
      expect(task).toMatchObject({
        name: LIVE_NAME,
        project: "p1",
        evals: ["cfg-1"],
        run_type: "continuous",
        row_type: "sessions",
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Eval created",
        expect.objectContaining({ variant: "success" }),
      );
      await waitFor(() =>
        expect(screen.queryByRole("presentation")).toBeNull(),
      );
      expect(await screen.findByText("1/4 done")).toBeInTheDocument();
      expect(evalTile()).toHaveTextContent("Done");
    });

    it.each([
      [
        "paused",
        "A matching eval is saved but paused. Resume it to keep answering.",
        "warning",
      ],
      ["running", "A matching eval is already saved.", "info"],
    ])(
      "says so when the create hands back a matching %s task, linking to it",
      async (status, text, variant) => {
        state.matched = status;
        renderCard();
        const drawer = await openDrawer();
        await within(drawer).findByText("1,000 of 4,210 sessions");
        await act(async () => {
          fireEvent.click(
            within(drawer).getByRole("button", { name: "Create eval" }),
          );
        });
        expect(posts("/task")).toHaveLength(1);
        expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          text,
          expect.objectContaining({ variant }),
        );
        await waitFor(() =>
          expect(screen.queryByRole("presentation")).toBeNull(),
        );
        expect(
          screen.queryByText(
            "Creation unconfirmed. Check Tasks before creating another.",
          ),
        ).toBeNull();
        // View task opens the task the server handed back.
        const [[, { action }]] = vi.mocked(enqueueSnackbar).mock.calls;
        render(<ThemeProvider theme={theme}>{action()}</ThemeProvider>);
        fireEvent.click(screen.getByRole("button", { name: "View task" }));
        expect(screen.getByTestId("location")).toHaveTextContent(
          `/dashboard/tasks/${TASK_ID}`,
        );
      },
    );

    it("starts nothing when a task was saved since the page read the list", async () => {
      renderCard();
      const drawer = await openDrawer();
      await within(drawer).findByText("1,000 of 4,210 sessions");
      state.tasks = [liveRow()];
      await act(async () => {
        fireEvent.click(
          within(drawer).getByRole("button", { name: "Create eval" }),
        );
      });
      expect(posts("/start")).toHaveLength(0);
      expect(posts("/task")).toHaveLength(0);
      expect(await screen.findByText("1/4 done")).toBeInTheDocument();
    });

    it("leaves the step undone with the error when the start fails", async () => {
      state.failStart = {
        statusCode: 400,
        result: "That scope can't be read.",
      };
      renderCard();
      const drawer = await openDrawer();
      await within(drawer).findByText("1,000 of 4,210 sessions");
      await act(async () => {
        fireEvent.click(
          within(drawer).getByRole("button", { name: "Create eval" }),
        );
      });
      expect(
        within(drawer).getByText("That scope can't be read."),
      ).toBeInTheDocument();
      expect(posts("/task")).toHaveLength(0);
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      fireEvent.click(within(drawer).getByRole("button", { name: "Cancel" }));
      await waitFor(() =>
        expect(screen.queryByRole("presentation")).toBeNull(),
      );
      expect(screen.getByText("0/4 done")).toBeInTheDocument();
      expect(evalTile()).toHaveTextContent("Every new session");
    });

    it("keeps the step undone when the live task isn't saved, and a retry doesn't start the run again", async () => {
      state.failCreate = { statusCode: 500, result: "boom" };
      renderCard();
      const drawer = await openDrawer();
      await within(drawer).findByText("1,000 of 4,210 sessions");
      await act(async () => {
        fireEvent.click(
          within(drawer).getByRole("button", { name: "Create eval" }),
        );
      });
      expect(
        within(drawer).getByText(
          "Creation unconfirmed. Check Tasks before creating another.",
        ),
      ).toBeInTheDocument();
      expect(within(drawer).getAllByText("Started")).toHaveLength(2);
      expect(screen.getByText("0/4 done")).toBeInTheDocument();
      expect(posts("/start")).toHaveLength(1);

      state.failCreate = null;
      await act(async () => {
        fireEvent.click(
          within(drawer).getByRole("button", { name: "Create eval" }),
        );
      });
      expect(posts("/start")).toHaveLength(1);
      expect(posts("/task")).toHaveLength(2);
      // The retry saved the task: the drawer and its error are gone.
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Eval created",
        expect.objectContaining({ variant: "success" }),
      );
      await waitFor(() =>
        expect(screen.queryByRole("presentation")).toBeNull(),
      );
      expect(
        screen.queryByText(
          "Creation unconfirmed. Check Tasks before creating another.",
        ),
      ).toBeNull();
      expect(await screen.findByText("1/4 done")).toBeInTheDocument();
    });
  });
});
