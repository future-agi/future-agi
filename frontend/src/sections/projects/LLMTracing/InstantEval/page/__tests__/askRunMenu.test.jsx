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
import { readHandoff } from "src/sections/projects/observeHandoff";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { VIEWER_CANT_RUN } from "src/sections/projects/runPermission";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const capabilities = vi.hoisted(() => ({ denied: new Set() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get, post: http.post },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: (feature) => capabilities.denied.has(feature),
}));
vi.mock("../../results/KeepAnswering", () => ({ default: () => null }));

import AskRunView from "../AskRunView";

const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  templateId: "template-1",
  question: "Was the issue resolved?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const theme = createTheme({ palette: palette("light") });
const row = (i, answer = "No") => ({
  id: `s${i}`,
  time: "2026-10-13T14:00:00Z",
  label: `Session ${i}`,
  user_id: `user-${i}`,
  facets: {},
  answers: { [CONFIG]: { answer, confidence: 0.9, status: "completed" } },
});
const response = (rows, total, next = null) => ({
  data: { result: { rows, total, next_cursor: next } },
});
const runOf = (extra = {}) => ({
  taskId: "task-1",
  status: "done",
  questions: [QUESTION],
  records: null,
  summary: {
    total: 53,
    counts: { [CONFIG]: { Yes: 50, No: 3 } },
    unsure: {},
    groups: {},
  },
  unit: "sessions",
  tz: "UTC",
  window: ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"],
  total: 53,
  answered: 53,
  failed: 0,
  pending: 0,
  notRead: 0,
  sample: null,
  control: vi.fn().mockResolvedValue({}),
  refetch: vi.fn(),
  ...extra,
});

function Where() {
  const location = useLocation();
  return (
    <output data-testid="where">{location.pathname + location.search}</output>
  );
}

function renderRun(run, { hub = true, ...props } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <InsightsHubContext.Provider
          value={{ inHub: hub, projectId: "project-1", setProject: () => {} }}
        >
          <MemoryRouter>
            <AskRunView
              projectId="project-1"
              run={run}
              unit={run.unit}
              {...props}
            />
            <Where />
          </MemoryRouter>
        </InsightsHubContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

const openMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
const item = (name) => screen.getByRole("menuitem", { name });
const handoff = () => {
  const url = new URL(
    screen.getByTestId("where").textContent,
    "http://app.test",
  );
  return {
    path: url.pathname,
    seed: readHandoff(url.searchParams.get("seed")),
  };
};
const compactCalls = () =>
  http.get.mock.calls.filter(([, options]) => options?.params?.compact);

beforeEach(() => {
  capabilities.denied = new Set();
  http.get.mockReset();
  http.post.mockReset();
  http.get.mockResolvedValue(response([], 0));
  globalThis.sessionStorage?.clear?.();
});

describe("the run's menu outside the Insights hub", () => {
  it("adds nothing", async () => {
    renderRun(runOf(), { hub: false, onEditAsNew: vi.fn() });
    openMenu();
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((entry) => entry.textContent),
    ).toEqual(["Edit evaluator", "Copy link to this run"]);
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });
});

describe("Edit as a new question", () => {
  it("hands the run's questions, unit and scope to the composer", async () => {
    const onEditAsNew = vi.fn();
    renderRun(runOf(), { onEditAsNew });
    openMenu();
    fireEvent.click(item("Edit as a new question"));
    // The third is the run's scope as a hand-off, so the composer keeps its
    // date and filters.
    expect(onEditAsNew).toHaveBeenCalledExactlyOnceWith(
      [QUESTION],
      "sessions",
      expect.objectContaining({ unit: "sessions", window: runOf().window }),
    );
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });
});

describe("Delete", () => {
  it("asks first, then deletes the run and says so", async () => {
    http.post.mockResolvedValue({ data: { status: true, result: {} } });
    const onDeleted = vi.fn();
    renderRun(runOf(), { onDeleted });
    openMenu();
    fireEvent.click(item("Delete"));
    expect(http.post).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Delete this run?")).toBeInTheDocument();
    const confirm = within(dialog).getByRole("button", { name: "Delete" });
    expect(confirm).toHaveClass("MuiButton-containedError");
    await act(async () => fireEvent.click(confirm));
    expect(http.post).toHaveBeenCalledTimes(1);
    const [url, body] = http.post.mock.calls[0];
    expect(url).toContain("mark_eval_tasks_deleted");
    expect(body).toEqual({ eval_task_ids: ["task-1"] });
    expect(onDeleted).toHaveBeenCalledExactlyOnceWith("task-1");
  });

  it("deletes nothing when the dialog is cancelled", async () => {
    const onDeleted = vi.fn();
    renderRun(runOf(), { onDeleted });
    openMenu();
    fireEvent.click(item("Delete"));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(http.post).not.toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });

  it("says why a delete was refused and keeps the run", async () => {
    http.post.mockRejectedValue({ statusCode: 400 });
    const onDeleted = vi.fn();
    renderRun(runOf(), { onDeleted });
    openMenu();
    fireEvent.click(item("Delete"));
    await act(async () =>
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      ),
    );
    expect(onDeleted).not.toHaveBeenCalled();
    expect(
      await screen.findByText("The run couldn't be deleted."),
    ).toBeInTheDocument();
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  const STALLED = { status: "stalled", pending: 10, answered: 43 };
  const RUNNING_REFUSAL = {
    statusCode: 400,
    result: "Cannot delete running eval tasks. Pause them first.",
  };
  it("reads a stalled run again and says why, pausing nothing, when it was resumed meanwhile", async () => {
    const onDeleted = vi.fn();
    const run = runOf(STALLED);
    renderRun(run, { onDeleted });
    openMenu();
    fireEvent.click(item("Delete"));
    // Resumed by someone else while the dialog is open: answering again.
    http.post.mockRejectedValue(RUNNING_REFUSAL);
    await act(async () =>
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      ),
    );
    expect(await screen.findByText(RUNNING_REFUSAL.result)).toBeInTheDocument();
    // One request, the delete: nothing paused, stopped or tried again.
    expect(http.post.mock.calls.map(([url]) => url)).toEqual([
      expect.stringContaining("mark_eval_tasks_deleted"),
    ]);
    expect(run.refetch).toHaveBeenCalledTimes(1);
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it("is off while the run is still being answered", async () => {
    renderRun(runOf({ status: "running", pending: 10, answered: 43 }), {
      onDeleted: vi.fn(),
    });
    openMenu();
    // The item says why, under its name.
    const off = item(/^Delete/);
    expect(off).toHaveAttribute("aria-disabled", "true");
    expect(off).toHaveTextContent("Pause or stop the run first");
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });

  it("is off for a Viewer, who reads the run but can't change it", async () => {
    const onDeleted = vi.fn();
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
              value={{
                inHub: true,
                projectId: "project-1",
                setProject: () => {},
              }}
            >
              <MemoryRouter>
                <AskRunView
                  projectId="project-1"
                  run={runOf()}
                  unit="sessions"
                  onDeleted={onDeleted}
                  onEditAsNew={vi.fn()}
                />
              </MemoryRouter>
            </InsightsHubContext.Provider>
          </ThemeProvider>
        </QueryClientProvider>
      </AuthContext.Provider>,
    );
    openMenu();
    expect(item("Delete")).toHaveAttribute("aria-disabled", "true");
    expect(item("Delete")).toHaveAttribute("title", VIEWER_CANT_RUN);
    expect(item("Edit as a new question")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(http.post).not.toHaveBeenCalled();
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });
});

describe("Explain in Insights", () => {
  it("opens a report on the No answers of a Yes/No question", async () => {
    http.get.mockImplementation((url, { params }) =>
      Promise.resolve(
        params.compact
          ? response([row(1), row(2), row(3)], 3)
          : response([], 0),
      ),
    );
    renderRun(runOf());
    openMenu();
    await act(async () => fireEvent.click(item("Explain “No” in Insights")));
    await waitFor(() =>
      expect(handoff().path).toBe("/dashboard/insights/project-1/reports"),
    );
    const [, { params }] = compactCalls()[0];
    expect(params).toMatchObject({
      eval_task_id: "task-1",
      config_id: CONFIG,
      answer: "No",
      page_size: 300,
    });
    const { seed } = handoff();
    expect(seed.question).toBe(
      "Why did these sessions get “No” for “Was the issue resolved?”?",
    );
    expect(seed.population.map((entry) => entry.id)).toEqual([
      "s1",
      "s2",
      "s3",
    ]);
    expect(seed.label).toBe("No · Was the issue resolved?");
    expect(seed.source).toBe("Instant eval: Was the issue resolved?");
  });

  it("hands over at most 300 of an answer's rows, and says so", async () => {
    const many = Array.from({ length: 300 }, (_, i) => row(i));
    http.get.mockImplementation((url, { params }) =>
      Promise.resolve(
        params.compact ? response(many, 380, "more") : response([], 0),
      ),
    );
    const run = runOf();
    run.summary = {
      ...run.summary,
      counts: { [CONFIG]: { Yes: 50, No: 380 } },
    };
    renderRun(run);
    openMenu();
    await act(async () => fireEvent.click(item("Explain “No” in Insights")));
    await waitFor(() =>
      expect(handoff().path).toBe("/dashboard/insights/project-1/reports"),
    );
    // One page of 300: the cursor past it is never read.
    expect(compactCalls()).toHaveLength(1);
    expect(compactCalls()[0][1].params.page_size).toBe(300);
    const { seed } = handoff();
    expect(seed.population).toHaveLength(300);
    expect(seed.label).toBe("No · Was the issue resolved? · 300 of 380");
  });

  // The answer the charts mark as the one you want less of, not "No".
  it.each([
    ["names", { problemAnswer: "Yes" }],
    [
      "is an example asked as offered, which names",
      { question: "Is the customer frustrated or upset?" },
    ],
  ])(
    "asks about the answer a question that %s as the one to have less of",
    async (_why, extra) => {
      const question = { ...QUESTION, ...extra };
      http.get.mockImplementation((url, { params }) =>
        Promise.resolve(
          params.compact
            ? response([row(1, "Yes"), row(2, "Yes")], 2)
            : response([], 0),
        ),
      );
      renderRun(runOf({ questions: [question] }));
      openMenu();
      expect(
        screen.queryByRole("menuitem", { name: "Explain “No” in Insights" }),
      ).toBeNull();
      await act(async () => fireEvent.click(item("Explain “Yes” in Insights")));
      await waitFor(() =>
        expect(handoff().path).toBe("/dashboard/insights/project-1/reports"),
      );
      const [, { params }] = compactCalls()[0];
      expect(params).toMatchObject({
        eval_task_id: "task-1",
        config_id: CONFIG,
        answer: "Yes",
      });
      expect(handoff().seed.question).toBe(
        `Why did these sessions get “Yes” for “${question.question}”?`,
      );
    },
  );

  it("asks about the most common category of a category question", async () => {
    const question = {
      ...QUESTION,
      question: "What did the user want?",
      answerType: "category",
      labels: ["Billing", "Refund"],
    };
    const run = runOf({ questions: [question] });
    run.summary = {
      ...run.summary,
      counts: { [CONFIG]: { Billing: 10, Refund: 30 } },
    };
    renderRun(run);
    openMenu();
    expect(item("Explain “Refund” in Insights")).toBeInTheDocument();
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });

  it("is off for an answer no row has", async () => {
    const run = runOf();
    run.summary = { ...run.summary, counts: { [CONFIG]: { Yes: 53 } } };
    renderRun(run);
    openMenu();
    expect(item("Explain “No” in Insights")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await waitFor(() => expect(http.get).toHaveBeenCalled());
  });

  it("opens the hub Reports tab when Insights is denied instead of the legacy observe path", async () => {
    capabilities.denied = new Set(["insights"]);
    renderRun(runOf());
    openMenu();
    await act(async () => fireEvent.click(item("Explain “No” in Insights")));
    expect(handoff().path).toBe("/dashboard/insights/project-1/reports");
    expect(compactCalls()).toHaveLength(0);
  });
});
