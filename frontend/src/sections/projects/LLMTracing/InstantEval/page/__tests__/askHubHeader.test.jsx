/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";

const fakes = vi.hoisted(() => ({
  estimate: vi.fn(),
  findTask: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: fakes.snackbar,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("../../results/KeepAnswering", () => ({ default: () => null }));
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  estimateAsk: fakes.estimate,
  findContinuousTask: fakes.findTask,
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
}));
vi.mock("../useAskRows", () => ({
  useAskRows: () => ({
    rows: [],
    total: 0,
    isLoading: false,
    hasMore: false,
    isFetchingMore: false,
    loadMore: () => {},
  }),
  fetchRowIds: vi.fn(async () => []),
  downloadRowsCsv: vi.fn(),
}));
vi.mock("../viz", async (importOriginal) => ({
  ...(await importOriginal()),
  AskTimeline: () => null,
  AskPatterns: () => null,
  AskHeatmap: () => null,
}));

import AskComposer from "../AskComposer";
import AskRunView from "../AskRunView";

const theme = createTheme({ palette: palette("light") });
const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  question: "Was the issue resolved?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const ESTIMATE = {
  population: 4,
  population_is_lower_bound: false,
  rows_to_read: 4,
  questions: 1,
  credits_estimate: null,
  seconds_estimate: 10,
  needs_confirm: false,
  max_rows: 100000,
  confirm_rows: 5000,
  default_sample_size: null,
  sessions_per_user: null,
  credits_per_answer: null,
  choices: [
    {
      sample_size: null,
      rows_to_read: 4,
      seconds_estimate: 10,
      needs_confirm: false,
      allowed: true,
    },
  ],
};
const HUB = { inHub: true, projectId: "project-1", setProject: () => {} };

const runOf = (extra = {}) => ({
  taskId: "task-1",
  status: "running",
  questions: [QUESTION],
  records: null,
  summary: {
    total: 10,
    counts: { [CONFIG]: { Yes: 2, No: 1 } },
    unsure: {},
    groups: {},
    scope: { label: "Past 7D", filters: [] },
  },
  unit: "traces",
  window: ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"],
  total: 10,
  answered: 3,
  failed: 0,
  pending: 7,
  notRead: 0,
  sample: null,
  control: vi.fn(),
  refetch: vi.fn(),
  ...extra,
});

const doneRun = (extra = {}) =>
  runOf({ status: "done", answered: 10, pending: 0, ...extra });

const SAMPLE = {
  is_sample: true,
  can_extend: false,
  population: 184000,
  population_is_lower_bound: false,
  requested: 1000,
  read: 1000,
  next_size: 0,
};

// One client across rerenders, so a run can move from state to state.
function wrapper({ hub = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return function wrap(ui) {
    const page = (
      <AuthContext.Provider
        value={{
          authenticated: true,
          user: { id: "user-1" },
          role: "workspace_member",
        }}
      >
        <QueryClientProvider client={client}>
          <ThemeProvider theme={theme}>
            <MemoryRouter>{ui}</MemoryRouter>
          </ThemeProvider>
        </QueryClientProvider>
      </AuthContext.Provider>
    );
    return hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {page}
      </InsightsHubContext.Provider>
    ) : (
      page
    );
  };
}

const runView = (run) => (
  <AskRunView
    projectId="project-1"
    run={run}
    unit={run.unit}
    scope={{ label: "Past 7D", filters: [] }}
  />
);

beforeEach(() => {
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(ESTIMATE);
  fakes.findTask.mockReset();
  fakes.findTask.mockResolvedValue(undefined);
  fakes.snackbar.mockReset();
});

describe("a hub Ask run's header", () => {
  it("shows the answer type as a chip and a sample as Random N of M", () => {
    render(
      wrapper()(
        runView(doneRun({ total: 1000, answered: 1000, sample: SAMPLE })),
      ),
    );
    const chip = screen.getByText("Yes / No");
    expect(chip.closest(".MuiChip-root")).not.toBeNull();
    const metaText = screen.getByText(/Random 1,000 of 184,000/);
    expect(metaText).not.toHaveTextContent("Yes / No");
    expect(metaText).not.toHaveTextContent("1,000 traces");
  });

  it("counts a Categories question's labels on its chip", () => {
    const question = {
      ...QUESTION,
      answerType: "category",
      labels: ["Billing", "Refund", "Other"],
    };
    render(wrapper()(runView(doneRun({ questions: [question] }))));
    const chip = screen.getByText("Categories · 3");
    expect(chip.closest(".MuiChip-root")).not.toBeNull();
    expect(screen.queryByText(/3 categories/)).toBeNull();
  });

  it("leaves the Observe header as it was", () => {
    render(
      wrapper({ hub: false })(
        runView(doneRun({ total: 1000, answered: 1000, sample: SAMPLE })),
      ),
    );
    expect(screen.getByText(/^Yes \/ No · Traces · /)).toHaveTextContent(
      "1,000 traces",
    );
    // No answer-type chip: the type stays the meta line's first words.
    expect(screen.queryByText("Yes / No")).toBeNull();
    expect(screen.queryByText(/Random 1,000/)).toBeNull();
    expect(fakes.findTask).not.toHaveBeenCalled();
    expect(screen.queryByText("Live")).toBeNull();
  });
});

describe("a hub Ask run's Live dot", () => {
  it("shows Live when a running live task answers these questions", async () => {
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "running" });
    render(wrapper()(runView(doneRun())));
    const live = await screen.findByText("Live");
    expect(live.parentElement).toHaveAttribute(
      "title",
      "Keeps answering every new trace",
    );
    expect(fakes.findTask).toHaveBeenCalledWith({
      projectId: "project-1",
      items: [QUESTION],
      scopeFilters: [],
      unit: "traces",
      userId: "user-1",
    });
  });

  it("shows Live for a pending live task too", async () => {
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "pending" });
    render(wrapper()(runView(doneRun())));
    expect(await screen.findByText("Live")).toBeInTheDocument();
  });

  it("shows no Live dot for a paused task, when none is found, or when the lookup fails", async () => {
    fakes.findTask.mockResolvedValue({ id: "live-1", status: "paused" });
    const first = render(wrapper()(runView(doneRun())));
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Live")).toBeNull();
    first.unmount();

    fakes.findTask.mockResolvedValue(undefined);
    const second = render(wrapper()(runView(doneRun())));
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("Live")).toBeNull();
    second.unmount();

    fakes.findTask.mockRejectedValue(new Error("lookup failed"));
    render(wrapper()(runView(doneRun())));
    await waitFor(() => expect(fakes.findTask).toHaveBeenCalledTimes(3));
    expect(screen.queryByText("Live")).toBeNull();
  });

  it("doesn't look for a live task on a sessions run", () => {
    render(wrapper()(runView(doneRun({ unit: "sessions" }))));
    expect(fakes.findTask).not.toHaveBeenCalled();
  });
});

describe("a hub Ask run finishing", () => {
  it("toasts once when a run seen answering is done", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "“Was the issue resolved?” · 10 traces answered",
      { variant: "success" },
    );
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
  });

  it("doesn't toast for a run that finished with nothing answered", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf())));
    view.rerender(wrap(runView(doneRun({ answered: 0 }))));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("doesn't toast for a run opened already done", () => {
    const wrap = wrapper();
    const view = render(wrap(runView(runOf({ status: "loading" }))));
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("doesn't toast on Observe", () => {
    const wrap = wrapper({ hub: false });
    const view = render(wrap(runView(runOf())));
    view.rerender(wrap(runView(doneRun())));
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });
});

const composer = (props = {}) => (
  <AskComposer
    projectId="project-1"
    unit="sessions"
    scope={{ filters: [], dateOption: "7D" }}
    onScopeChange={() => {}}
    onAsk={() => {}}
    {...props}
  />
);

const askButton = async () => {
  const ask = await screen.findByRole("button", {
    name: "Ask Jev about 4 sessions",
  });
  await waitFor(() => expect(ask).toBeEnabled());
  return ask;
};

describe("the hub Ask button", () => {
  it("looks disabled until a question exists, and says so when pressed", async () => {
    const onAsk = vi.fn();
    render(wrapper()(composer({ onAsk })));
    const ask = await askButton();
    expect(ask).toHaveAttribute("aria-disabled", "true");
    ask.focus();
    fireEvent.click(ask);
    expect(fakes.snackbar).toHaveBeenCalledWith("Write a question first", {
      variant: "info",
    });
    expect(screen.getByRole("textbox", { name: "Question 1" })).toHaveFocus();
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("puts what Ask reads and saves in a tooltip, not a line under it", async () => {
    render(wrapper()(composer()));
    const ask = await askButton();
    expect(screen.queryByText(/Each question is saved/)).toBeNull();
    fireEvent.mouseOver(ask);
    expect(
      await screen.findByText("Saved as a reusable Jev evaluator"),
    ).toBeInTheDocument();
    expect(screen.getByText("4 sessions · about 10 s")).toBeInTheDocument();
  });

  it("asks for a second label on a Categories question", async () => {
    const onAsk = vi.fn();
    render(
      wrapper()(
        composer({
          onAsk,
          initialQuestions: [
            {
              question: "Which plan is this about?",
              answerType: "category",
              categories: ["Pro"],
              definitions: {},
            },
          ],
        }),
      ),
    );
    const ask = await askButton();
    expect(ask).not.toHaveAttribute("aria-disabled");
    fireEvent.click(ask);
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "A Categories question needs at least 2 labels",
      { variant: "info" },
    );
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("asks a written question with no toast", async () => {
    const onAsk = vi.fn();
    render(
      wrapper()(
        composer({
          onAsk,
          initialQuestions: [
            {
              question: "Was the issue resolved?",
              answerType: "yes_no",
              categories: [],
              definitions: {},
            },
          ],
        }),
      ),
    );
    const ask = await askButton();
    expect(ask).toHaveClass("MuiButton-containedPrimary");
    fireEvent.click(ask);
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(fakes.snackbar).not.toHaveBeenCalled();
  });

  it("leaves the Observe Ask button as it was", async () => {
    const onAsk = vi.fn();
    render(wrapper({ hub: false })(composer({ onAsk })));
    const ask = await askButton();
    expect(ask).not.toHaveAttribute("aria-disabled");
    expect(screen.getByText(/Each question is saved/)).toBeInTheDocument();
    fireEvent.click(ask);
    expect(fakes.snackbar).not.toHaveBeenCalled();
    expect(onAsk).not.toHaveBeenCalled();
  });
});
