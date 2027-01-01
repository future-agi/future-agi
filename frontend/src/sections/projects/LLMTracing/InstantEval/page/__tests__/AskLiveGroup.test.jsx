import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const history = vi.hoisted(() => ({ runs: [] }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get, post: http.post },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvalHistory: () => ({
    runs: history.runs,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

// The project's saved explanations, for a live card's "Why?": off unless a
// test turns it on.
const why = vi.hoisted(() => ({ on: false, data: [], asked: [] }));
vi.mock("src/sections/topics/why/whyList", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyInTopics: () => ({ on: why.on, projectId: "p1" }),
  useWhyExplanations: (projectId, options) => {
    why.asked.push({ projectId, ...options });
    return { data: why.data };
  },
}));

import AskRail from "../AskRail";

const theme = createTheme({ palette: palette("light") });
const QUESTION = "Did the user get help?";
// Rows of list_eval_tasks as the backend serializes them.
const task = (extra = {}) => ({
  id: "live-1",
  name: `Instant eval (live) · ${QUESTION}`,
  status: "running",
  run_type: "continuous",
  row_type: "sessions",
  filters_applied: {},
  created_at: "2026-12-01T10:00:00Z",
  evals_applied: [QUESTION],
  ...extra,
});
const PAST_RUN = {
  taskId: "past-1",
  name: "Instant eval · Was it resolved?",
  status: "completed",
  unit: "sessions",
  rows: 20,
  createdAt: new Date().toISOString(),
  answered: 20,
  pending: 0,
  items: [
    {
      configId: "q1",
      question: "Was it resolved?",
      labels: ["Yes", "No"],
      answerType: "yes_no",
    },
  ],
  counts: { q1: { Yes: 12, No: 8 } },
};
const ok = (result) => ({ data: { status: true, result } });
const isList = (url) => url.includes("list_eval_tasks");
const isLogs = (url) => url.includes("get_eval_task_logs");

function Where() {
  const location = useLocation();
  return <output data-testid="where">{location.pathname}</output>;
}

function renderRail({ hub = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <InsightsHubContext.Provider
          value={{
            inHub: hub,
            projectId: "p1",
            setProject: () => {},
            unitWord: "session",
          }}
        >
          <MemoryRouter>
            <AskRail
              projectId="p1"
              configsById={{}}
              onToggle={vi.fn()}
              onNew={vi.fn()}
              onOpen={vi.fn()}
            />
            <Where />
          </MemoryRouter>
        </InsightsHubContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

// The task list is `tables` in turn, the last one after that, a page of it
// as asked; each task's logs say how many answers it saved: `answered`, or
// `answered(taskId)`.
function serve(tables, answered = 42) {
  let call = 0;
  http.get.mockImplementation((url, { params } = {}) => {
    if (isList(url)) {
      const table = tables[Math.min(call, tables.length - 1)];
      call += 1;
      const from = params.page_number * params.page_size;
      const page = table.slice(from, from + params.page_size);
      return Promise.resolve(
        ok({ table: page, metadata: { total_rows: table.length }, config: [] }),
      );
    }
    if (isLogs(url))
      return Promise.resolve(
        ok({
          success_count:
            typeof answered === "function"
              ? answered(params.eval_task_id)
              : answered,
          eval_task_id: params.eval_task_id,
        }),
      );
    return Promise.reject(new Error(`unexpected ${url}`));
  });
}

const listCalls = () => http.get.mock.calls.filter(([url]) => isList(url));
const logCalls = () => http.get.mock.calls.filter(([url]) => isLogs(url));
const STOP = `Stop answering: ${QUESTION}`;
const PAUSE_PATH = "/tracer/eval-task/pause_eval_task/";

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  toast.mockReset();
  history.runs = [PAST_RUN];
  why.on = false;
  why.data = [];
  why.asked = [];
});

describe("a live question's Why?", () => {
  const explained = (extra = {}) => ({
    id: "e9",
    status: "completed",
    metric: { type: "ask_answer", task_id: "live-1", label: "No" },
    created_at: "2026-12-10T10:00:00Z",
    ...extra,
  });

  it("opens the explanation of its answers, coming back to Ask", async () => {
    why.on = true;
    why.data = [
      explained({ id: "old", created_at: "2026-12-01T10:00:00Z" }),
      explained(),
      explained({ id: "other", metric: { type: "ask_answer", task_id: "x" } }),
    ];
    serve([[task()]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(why.asked.at(-1)).toMatchObject({ projectId: "p1", enabled: true });
    fireEvent.click(within(group).getByTestId("ask-live-why"));
    // The newest finished one, not the task's page.
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/insights/p1/reports/why/e9",
    );
  });

  it("is offered only when its answers have an explanation", async () => {
    why.on = true;
    why.data = [explained({ status: "running" })];
    serve([[task()]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).queryByTestId("ask-live-why")).toBeNull();
  });
});

describe("the rail's Always on group", () => {
  it("lists live questions after Today's runs, with a live count", async () => {
    serve([
      [
        task(),
        // Not live: a finished run, a stopped task, and another task whose
        // name only contains the prefix.
        task({ id: "run-1", run_type: "historical" }),
        task({ id: "paused-1", status: "paused" }),
        task({ id: "other-1", name: "Copy of Instant eval (live) · x" }),
      ],
    ]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    const cards = within(group).getAllByRole("link");
    expect(cards).toHaveLength(1);
    expect(cards[0]).toHaveAccessibleName(
      `Open the live question: ${QUESTION}`,
    );
    expect(
      await within(group).findByText("Live · 42 answered"),
    ).toBeInTheDocument();
    // After Today's runs, as the design orders the rail.
    const today = screen.getByText("Today");
    expect(
      group.compareDocumentPosition(today) & Node.DOCUMENT_POSITION_PRECEDING,
    ).toBeTruthy();
    expect(listCalls()[0][1].params).toMatchObject({
      project_id: "p1",
      name: "Instant eval (live)",
    });
  });

  it("reaches a live question behind a page of stopped ones", async () => {
    const stopped = Array.from({ length: 10 }, (_, n) =>
      task({ id: `paused-${n}`, status: "paused" }),
    );
    serve([[...stopped, task({ id: "live-older" })]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    // Not "nothing is live": only nothing on this page.
    expect(
      within(group).getByText("No live questions on this page."),
    ).toBeInTheDocument();
    expect(within(group).queryAllByRole("link")).toHaveLength(0);
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: "Next" }));
    });
    const card = await within(group).findByRole("link", {
      name: `Open the live question: ${QUESTION}`,
    });
    expect(listCalls().at(-1)[1].params).toMatchObject({
      page_number: 1,
      page_size: 10,
    });
    fireEvent.click(card);
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/tasks/live-older",
    );
  });

  it("reads the answer count of every card it shows, a page at a time", async () => {
    const running = Array.from({ length: 11 }, (_, n) =>
      task({ id: `live-${n + 1}` }),
    );
    serve([running], (taskId) => Number(taskId.slice("live-".length)));
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).getAllByRole("link")).toHaveLength(10);
    expect(
      await within(group).findByText("Live · 10 answered"),
    ).toBeInTheDocument();
    const counted = () =>
      new Set(
        http.get.mock.calls
          .filter(([url]) => isLogs(url))
          .map(([, { params }]) => params.eval_task_id),
      );
    expect(counted().size).toBe(10);
    // The eleventh card is on the next page, and reads its count there.
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: "Next" }));
    });
    expect(
      await within(group).findByText("Live · 11 answered"),
    ).toBeInTheDocument();
    expect(within(group).getAllByRole("link")).toHaveLength(1);
    expect(counted().has("live-11")).toBe(true);
  });

  it("says when the live questions couldn't be read, and reads them again", async () => {
    let reachable = false;
    http.get.mockImplementation((url) => {
      if (isList(url))
        return reachable
          ? Promise.resolve(
              ok({ table: [task()], metadata: { total_rows: 1 } }),
            )
          : Promise.reject({ statusCode: 503 });
      return Promise.resolve(ok({ success_count: 42 }));
    });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(
      within(group).getByText("Live questions couldn't be loaded."),
    ).toBeInTheDocument();
    expect(within(group).queryAllByRole("link")).toHaveLength(0);
    reachable = true;
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: "Retry" }));
    });
    expect(
      await within(group).findByRole("link", {
        name: `Open the live question: ${QUESTION}`,
      }),
    ).toBeInTheDocument();
    expect(
      within(group).queryByText("Live questions couldn't be loaded."),
    ).toBeNull();
  });

  it("keeps a live card's status and count current while it shows", async () => {
    vi.useFakeTimers();
    try {
      let status = "running";
      let answered = 42;
      http.get.mockImplementation((url) =>
        Promise.resolve(
          isList(url)
            ? ok({ table: [task({ status })], metadata: { total_rows: 1 } })
            : ok({ success_count: answered }),
        ),
      );
      const wait = (ms) =>
        act(async () => {
          await vi.advanceTimersByTimeAsync(ms);
        });
      renderRail();
      await wait(0);
      await wait(0);
      await wait(0);
      const group = screen.getByRole("region", { name: "Always on" });
      expect(within(group).getByText("Live · 42 answered")).toBeInTheDocument();
      // Answers land: a minute on, the card counts them.
      answered = 57;
      await wait(60_000);
      // Read again within the minute. React Query hands the result to React
      // with setTimeout(0), and on the fake clock a 0 ms timer set during an
      // advance falls due 1 ms later: the next ms renders it.
      expect(logCalls()).toHaveLength(2);
      await wait(1);
      expect(within(group).getByText("Live · 57 answered")).toBeInTheDocument();
      // Stopped from its task page: a minute on, the card is gone.
      status = "paused";
      await wait(60_000);
      await wait(1);
      expect(screen.queryByRole("region", { name: "Always on" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says Live without a count until the count is read", async () => {
    // The count never arrives.
    http.get.mockImplementation((url) =>
      isList(url)
        ? Promise.resolve(ok({ table: [task()] }))
        : new Promise(() => {}),
    );
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).getByText("Live")).toBeInTheDocument();
    expect(within(group).queryByText(/0 answered/)).toBeNull();
  });

  it("hides when no question is live", async () => {
    serve([[task({ status: "paused" })]]);
    renderRail();
    await waitFor(() => expect(listCalls()).toHaveLength(1));
    expect(screen.getByText("Was it resolved?")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Always on" })).toBeNull();
    expect(screen.queryByText("Always on")).toBeNull();
  });

  it("stops a live question and reads the list again", async () => {
    // The task stops only when its own pause request arrives.
    let status = "running";
    http.get.mockImplementation((url) =>
      Promise.resolve(
        isList(url)
          ? ok({ table: [task({ status })], metadata: { total_rows: 1 } })
          : ok({ success_count: 42 }),
      ),
    );
    http.post.mockImplementation((url) => {
      const sent = new URL(url, "http://app.test");
      if (
        sent.pathname === PAUSE_PATH &&
        sent.searchParams.get("eval_task_id") === "live-1"
      )
        status = "paused";
      return Promise.resolve(ok({ message: "Eval task paused" }));
    });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: STOP }));
    });
    expect(http.post).toHaveBeenCalledTimes(1);
    const [url, body] = http.post.mock.calls[0];
    const sent = new URL(url, "http://app.test");
    expect(sent.pathname).toBe(PAUSE_PATH);
    expect(sent.searchParams.get("eval_task_id")).toBe("live-1");
    expect(body).toEqual({});
    expect(toast).toHaveBeenCalledWith("Stopped. The answers so far are kept.");
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Always on" })).toBeNull(),
    );
    expect(listCalls()).toHaveLength(2);
    // Stop doesn't open the task.
    expect(screen.getByTestId("where")).not.toHaveTextContent("tasks");
  });

  it("says why a stop failed and keeps the card", async () => {
    serve([[task()]]);
    http.post.mockRejectedValue({ statusCode: 500 });
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    await act(async () => {
      fireEvent.click(within(group).getByRole("button", { name: STOP }));
    });
    expect(await within(group).findByRole("alert")).toHaveTextContent(
      "Couldn't stop it. Try again.",
    );
    expect(toast).not.toHaveBeenCalled();
    // Read again all the same: a Stop can fail after it took effect.
    expect(listCalls()).toHaveLength(2);
    expect(within(group).getAllByRole("link")).toHaveLength(1);
  });

  it("offers Stop only once a task is running", async () => {
    serve([[task({ status: "pending" })]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(within(group).getByText("Starting")).toBeInTheDocument();
    expect(within(group).getByRole("button", { name: STOP })).toBeDisabled();
  });

  it("keeps Stop off for a Viewer, who can read the live questions", async () => {
    serve([[task()]]);
    render(
      <AuthContext.Provider
        value={{
          authenticated: true,
          user: { id: "user-1" },
          role: "workspace_viewer",
        }}
      >
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <ThemeProvider theme={theme}>
            <InsightsHubContext.Provider
              value={{ inHub: true, projectId: "p1", setProject: () => {} }}
            >
              <MemoryRouter>
                <AskRail
                  projectId="p1"
                  configsById={{}}
                  onToggle={vi.fn()}
                  onNew={vi.fn()}
                  onOpen={vi.fn()}
                />
              </MemoryRouter>
            </InsightsHubContext.Provider>
          </ThemeProvider>
        </QueryClientProvider>
      </AuthContext.Provider>,
    );
    const group = await screen.findByRole("region", { name: "Always on" });
    expect(
      await within(group).findByText("Live · 42 answered"),
    ).toBeInTheDocument();
    expect(within(group).getByRole("button", { name: STOP })).toBeDisabled();
    expect(http.post).not.toHaveBeenCalled();
  });

  it("shows a live card's answers bar and Yes count, and since when it answers", async () => {
    serve([[task()]], 2295);
    const isRuns = (url) => url.includes("instant-eval/runs");
    const served = http.get.getMockImplementation();
    http.get.mockImplementation((url, options) =>
      isRuns(url)
        ? Promise.resolve(
            ok({
              runs: [
                {
                  task_id: "live-1",
                  status: "running",
                  run_type: "continuous",
                  unit: "sessions",
                  config_ids: ["c1"],
                  questions: [QUESTION],
                  counts: { c1: { Yes: 1620, No: 675 } },
                },
              ],
              has_more: false,
            }),
          )
        : served(url, options),
    );
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    const card = within(group).getByRole("link");
    expect(await within(card).findByText("1,620 Yes")).toBeInTheDocument();
    expect(
      within(card).getByRole("img", { name: "Answers: Yes 1620 · No 675" }),
    ).toBeInTheDocument();
    const runsCall = http.get.mock.calls.find(([url]) => isRuns(url));
    expect(runsCall[1].params).toMatchObject({ project_id: "p1", live: true });
    fireEvent.mouseOver(await within(card).findByText("Live · 2,295 answered"));
    expect(
      await screen.findByText(
        "Answers every new session as it arrives · 2,295 since Dec 1. Saved as an eval in Evals › Instant eval.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [{ counts_sampled: true, counts_row_limit: 10000 }, "42+"],
    [{ counts_sampled: false, counts_row_limit: 10000 }, "42"],
    [{}, "42"],
  ])(
    "marks a count read from the newest entries only with a + (%j)",
    async (countsWindow, shown) => {
      http.get.mockImplementation((url, { params } = {}) =>
        Promise.resolve(
          isList(url)
            ? ok({ table: [task()], metadata: { total_rows: 1 } })
            : ok({
                success_count: 42,
                eval_task_id: params.eval_task_id,
                ...countsWindow,
              }),
        ),
      );
      renderRail();
      const group = await screen.findByRole("region", { name: "Always on" });
      const badge = await within(group).findByText(`Live · ${shown} answered`);
      fireEvent.mouseOver(badge);
      expect(
        await screen.findByText(
          `Answers every new session as it arrives · ${shown} since Dec 1. Saved as an eval in Evals › Instant eval.`,
        ),
      ).toBeInTheDocument();
    },
  );

  it("words the group's tooltip in the project's unit", async () => {
    serve([[task()]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    fireEvent.mouseOver(
      within(group).getByRole("heading", { name: "Always on" }),
    );
    expect(
      await screen.findByText("Answers every new session"),
    ).toBeInTheDocument();
  });

  it("opens a live question's task", async () => {
    serve([[task()]]);
    renderRail();
    const group = await screen.findByRole("region", { name: "Always on" });
    fireEvent.click(within(group).getByRole("link"));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/tasks/live-1",
    );
  });
});

describe("outside the Insights hub", () => {
  it("shows no live group and reads no task list", async () => {
    serve([[task()]]);
    renderRail({ hub: false });
    expect(screen.getByText("Was it resolved?")).toBeInTheDocument();
    // Let any query that would start, start.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByText("Always on")).toBeNull();
    expect(http.get).not.toHaveBeenCalled();
  });
});
