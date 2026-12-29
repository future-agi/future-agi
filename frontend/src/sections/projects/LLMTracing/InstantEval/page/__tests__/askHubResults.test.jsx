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
import { MemoryRouter } from "react-router-dom";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { palette } from "src/theme/palette";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: http.get },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("../../results/KeepAnswering", () => ({ default: () => null }));
// Run again's Jev check (its own reads): a saved key, so the reads counted
// here are the answers table's alone.
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));

import AskRunView from "../AskRunView";
import {
  HUB_FIRST_ROWS as FIRST_ROWS,
  HUB_MORE_ROWS as MORE_ROWS,
} from "../askFormat";
import { ROWS_PAGE } from "../useAskRows";
import { summarizeRecords } from "../viz/askSummary";
import {
  QUESTIONS,
  SURE_OUTAGE_COUNT,
  syntheticRun,
} from "../viz/__tests__/fixtures/syntheticRun";

const CONFIG = "config-1";
const QUESTION = {
  configId: CONFIG,
  templateId: "template-1",
  question: "Was the issue resolved?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const theme = createTheme({ palette: palette("light") });
const HUB = { inHub: true, projectId: "project-1", setProject: () => {} };
const row = (i, answer = "Yes") => ({
  id: `s${i}`,
  time: "2026-10-13T14:00:00Z",
  label: `Session ${i}`,
  excerpt: `Customer question ${i}`,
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
    total: 60,
    counts: { [CONFIG]: { Yes: 57, No: 3 } },
    unsure: {},
    groups: {},
  },
  unit: "sessions",
  tz: "America/New_York",
  window: ["2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z"],
  total: 60,
  answered: 60,
  failed: 0,
  pending: 0,
  notRead: 0,
  sample: null,
  control: vi.fn().mockResolvedValue({}),
  refetch: vi.fn(),
  ...extra,
});

// The run page as the Ask tab mounts it: inside the Insights hub (`hub`) or
// on Observe.
function renderRun(run, { hub = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const page = (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <AskRunView projectId="project-1" run={run} unit={run.unit} />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
  return render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {page}
      </InsightsHubContext.Provider>
    ) : (
      page
    ),
  );
}

const table = () =>
  screen.getByRole("region", { name: "Sessions asked about" });
// Table rows, less the header.
const shownRows = () => within(table()).getAllByRole("row").length - 1;

beforeEach(() => {
  http.get.mockReset();
  globalThis.sessionStorage?.clear?.();
});

describe("the hub's answers table", () => {
  // 60 rows: a server page of 50, then one of 10.
  const serve = () =>
    http.get.mockImplementation((url, { params }) => {
      expect(params.page_size).toBe(ROWS_PAGE);
      return Promise.resolve(
        params.cursor === "page-2"
          ? response(
              Array.from({ length: 10 }, (_, i) => row(ROWS_PAGE + i)),
              60,
            )
          : response(
              Array.from({ length: ROWS_PAGE }, (_, i) => row(i)),
              60,
              "page-2",
            ),
      );
    });
  const pagesRead = () =>
    http.get.mock.calls.filter(([, { params }]) => params.cursor).length;

  it("shows 10 rows, then 25 more a click, reading the next page only when needed", async () => {
    serve();
    renderRun(runOf());
    await waitFor(() => expect(shownRows()).toBe(FIRST_ROWS));
    fireEvent.click(
      within(table()).getByRole("button", {
        name: `Show ${MORE_ROWS} more · 10 of 60 shown`,
      }),
    );
    expect(shownRows()).toBe(FIRST_ROWS + MORE_ROWS);
    // 35 of the 50 already read: no new page.
    expect(pagesRead()).toBe(0);

    fireEvent.click(
      within(table()).getByRole("button", {
        name: `Show ${MORE_ROWS} more · 35 of 60 shown`,
      }),
    );
    await waitFor(() => expect(shownRows()).toBe(60));
    expect(pagesRead()).toBe(1);
    expect(
      within(table()).queryByRole("button", { name: /^Show \d+ more/ }),
    ).toBeNull();
  });

  it("offers only the rows that are left", async () => {
    http.get.mockResolvedValue(
      response(
        Array.from({ length: 40 }, (_, i) => row(i)),
        40,
      ),
    );
    renderRun(runOf());
    await waitFor(() => expect(shownRows()).toBe(FIRST_ROWS));
    fireEvent.click(
      within(table()).getByRole("button", {
        name: `Show ${MORE_ROWS} more · 10 of 40 shown`,
      }),
    );
    expect(shownRows()).toBe(FIRST_ROWS + MORE_ROWS);
    fireEvent.click(
      within(table()).getByRole("button", {
        name: "Show 5 more · 35 of 40 shown",
      }),
    );
    expect(shownRows()).toBe(40);
  });

  it("keeps the rows read when the next page fails, and Show reads it again", async () => {
    // 120 rows: a first page of 50, then a next page that fails once.
    const cursors = [];
    let fail;
    http.get.mockImplementation((url, { params }) => {
      expect(params.page_size).toBe(ROWS_PAGE);
      if (!params.cursor)
        return Promise.resolve(
          response(
            Array.from({ length: ROWS_PAGE }, (_, i) => row(i)),
            120,
            "page-2",
          ),
        );
      cursors.push(params.cursor);
      if (cursors.length === 1)
        return new Promise((_, reject) => {
          fail = reject;
        });
      return Promise.resolve(
        response(
          Array.from({ length: ROWS_PAGE }, (_, i) => row(ROWS_PAGE + i)),
          120,
          "page-3",
        ),
      );
    });
    renderRun(runOf({ total: 120, answered: 120 }));
    await waitFor(() => expect(shownRows()).toBe(10));
    const more = () =>
      within(table()).getByRole("button", { name: /^Show 25 more/ });
    fireEvent.click(more());
    expect(shownRows()).toBe(35);
    expect(cursors).toEqual([]);

    // Past the 50 read: the next page is asked for, and fails.
    fireEvent.click(more());
    await waitFor(() => expect(cursors).toEqual(["page-2"]));
    await waitFor(() => expect(more()).toBeDisabled());
    await act(async () => {
      fail({ statusCode: 429 });
    });
    // The 50 read stay on screen, and Show can be clicked again.
    await waitFor(() => expect(more()).toBeEnabled());
    expect(shownRows()).toBe(50);

    // It asks for the same page again, for 25 more than are shown.
    fireEvent.click(more());
    await waitFor(() => expect(shownRows()).toBe(75));
    expect(cursors).toEqual(["page-2", "page-2"]);
  });

  it("goes back to 10 rows for a new selection, and when it is cleared", async () => {
    http.get.mockImplementation((url, { params }) =>
      Promise.resolve(
        params.answer === "No"
          ? response(
              Array.from({ length: 30 }, (_, i) => row(i, "No")),
              30,
            )
          : response(
              Array.from({ length: ROWS_PAGE }, (_, i) => row(i)),
              60,
              "page-2",
            ),
      ),
    );
    // What the user sees: 10 → 35 → 10 → 10.
    renderRun(runOf());
    await waitFor(() => expect(shownRows()).toBe(10));
    fireEvent.click(
      within(table()).getByRole("button", { name: /^Show 25 more/ }),
    );
    expect(shownRows()).toBe(35);
    fireEvent.click(screen.getByRole("button", { name: /^No 5% · 3$/ }));
    // The hub's table names the selection after its count, as the design
    // does, and clears it with Show all (Observe keeps its filter chip).
    await waitFor(() =>
      expect(
        within(table()).getByText(/· No · Was the issue resolved\?$/),
      ).toBeInTheDocument(),
    );
    await waitFor(() => expect(shownRows()).toBe(10));
    // Clear the selection: the whole run again, from its first 10.
    fireEvent.click(within(table()).getByRole("button", { name: "Show all" }));
    await waitFor(() =>
      expect(
        within(table()).queryByText(/· No · Was the issue resolved\?$/),
      ).toBeNull(),
    );
    await waitFor(() => expect(shownRows()).toBe(10));
  });

  it("keeps the 50-row pages on Observe", async () => {
    serve();
    renderRun(runOf(), { hub: false });
    await waitFor(() => expect(shownRows()).toBe(ROWS_PAGE));
    expect(
      within(table()).getByRole("button", {
        name: "Show 10 more · 50 of 60 shown",
      }),
    ).toBeInTheDocument();
  });
});

describe("the hub's selection bar", () => {
  const serveNo = () =>
    http.get.mockImplementation((url, { params }) =>
      Promise.resolve(
        params.answer === "No"
          ? response([row(1, "No"), row(2, "No"), row(3, "No")], 3)
          : response([row(4), row(5)], 60),
      ),
    );

  it("reads 'N sessions · <answer>: <question>'", async () => {
    serveNo();
    renderRun(runOf());
    fireEvent.click(screen.getByRole("button", { name: /^No 5% · 3$/ }));
    const bar = await screen.findByRole("region", { name: "Selected rows" });
    await waitFor(() =>
      expect(within(bar).getByText("3 sessions")).toBeInTheDocument(),
    );
    expect(
      within(bar).getByText("· No: Was the issue resolved?"),
    ).toBeInTheDocument();
    // The table names the selection after its count, as the hub's design
    // does.
    expect(
      within(table()).getByText(/· No · Was the issue resolved\?$/),
    ).toBeInTheDocument();
  });

  // While the selection's rows are read, the bar never shows the whole
  // run's count under the selection's label: it says it is counting, as the
  // table's header does.
  it("says Counting until the selection's rows are read", async () => {
    let release;
    const held = new Promise((resolve) => {
      release = resolve;
    });
    http.get.mockImplementation((url, { params }) =>
      params.answer === "No"
        ? held.then(() =>
            response([row(1, "No"), row(2, "No"), row(3, "No")], 3),
          )
        : Promise.resolve(response([row(4), row(5)], 60)),
    );
    renderRun(runOf());
    await waitFor(() => expect(shownRows()).toBe(2));
    fireEvent.click(screen.getByRole("button", { name: /^No 5% · 3$/ }));
    const bar = await screen.findByRole("region", { name: "Selected rows" });
    expect(within(bar).getByText("Counting the sessions…")).toBeInTheDocument();
    expect(within(bar).queryByText("60 sessions")).toBeNull();
    await act(async () => {
      release();
    });
    await waitFor(() =>
      expect(within(bar).getByText("3 sessions")).toBeInTheDocument(),
    );
    expect(within(bar).queryByText(/Counting/)).toBeNull();
  });

  it("counts in the run's unit", async () => {
    serveNo();
    renderRun(runOf({ unit: "traces" }));
    fireEvent.click(screen.getByRole("button", { name: /^No 5% · 3$/ }));
    const bar = await screen.findByRole("region", { name: "Selected rows" });
    await waitFor(() =>
      expect(within(bar).getByText("3 traces")).toBeInTheDocument(),
    );
    expect(
      within(bar).getByText("· No: Was the issue resolved?"),
    ).toBeInTheDocument();
  });

  it("keeps the Observe wording", async () => {
    serveNo();
    renderRun(runOf(), { hub: false });
    fireEvent.click(screen.getByRole("button", { name: /^No 5% · 3$/ }));
    const bar = await screen.findByRole("region", { name: "Selected rows" });
    expect(
      within(bar).getByText("No · Was the issue resolved?"),
    ).toBeInTheDocument();
    expect(within(bar).queryByText(/^· /)).toBeNull();
  });
});

describe("a pattern's Show in the hub", () => {
  // jsdom has no scrolling: record the calls.
  const scroll = vi.fn();
  const original = Element.prototype.scrollIntoView;
  beforeAll(() => {
    // The charts stop a window at "now": the synthetic run's evening.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
    Element.prototype.scrollIntoView = scroll;
  });
  afterEach(() => scroll.mockClear());
  afterAll(() => {
    vi.useRealTimers();
    Element.prototype.scrollIntoView = original;
  });

  // An outage of 30 sessions or more, so the hub's What stands out lists it.
  const patternRun = () => {
    const synthetic = syntheticRun({ outage: SURE_OUTAGE_COUNT });
    const summary = summarizeRecords({
      records: synthetic.records,
      questions: QUESTIONS,
      window: synthetic.window,
      unit: "sessions",
    });
    const n = synthetic.records.length;
    return runOf({
      questions: QUESTIONS,
      records: synthetic.records,
      summary,
      window: synthetic.window,
      total: n,
      answered: n,
    });
  };
  const showOutage = () => {
    const patterns = screen.getByRole("region", { name: "Patterns" });
    const item = within(patterns)
      .getByText(/2–5 PM/)
      .closest("li");
    // In the hub the whole callout is the button, as the design draws it.
    fireEvent.click(within(item).getByRole("button"));
  };

  it("scrolls to the answers table", () => {
    http.get.mockResolvedValue(response([], 0));
    renderRun(patternRun());
    showOutage();
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(scroll.mock.contexts[0]).toBe(table());
  });

  it("does not scroll on Observe", () => {
    http.get.mockResolvedValue(response([], 0));
    renderRun(patternRun(), { hub: false });
    showOutage();
    expect(scroll).not.toHaveBeenCalled();
  });
});
