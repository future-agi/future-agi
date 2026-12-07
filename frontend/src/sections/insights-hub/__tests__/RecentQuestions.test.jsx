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
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the HTTP call is faked: the endpoints, and so apiPath and the
// generated contract, are the real ones.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

import axios from "src/utils/axios";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import RecentQuestions from "../RecentQuestions.jsx";
import {
  RECENT_QUESTIONS_KEY,
  recentAnswer,
  recentRun,
} from "../recentQuestions.js";

const theme = createTheme({ palette: palette("light") });
const RECENT_URL = "/tracer/instant-eval/recent/";
const CAPABILITIES_URL = "/api/capabilities/";
const NOW = new Date("2026-12-07T12:00:00Z");

// A row as the recent endpoint lists it: History's row with its project and
// how its first question is answered.
const row = (overrides = {}) => ({
  task_id: "t1",
  name: "Instant eval · Was the issue resolved?",
  created_at: "2026-12-07T09:00:00Z",
  status: "completed",
  run_type: "historical",
  unit: "sessions",
  rows: 1204,
  config_ids: ["c1"],
  questions: ["Was the issue resolved?"],
  counts: { c1: { Yes: 746, No: 458 } },
  answered: 1204,
  pending: 0,
  project_id: "p1",
  project_name: "Support bot",
  answer_type: "yes_no",
  labels: ["Yes", "No"],
  ...overrides,
});

const CATEGORY = row({
  task_id: "t2",
  name: "Instant eval · What did they ask about?",
  created_at: "2026-12-05T12:00:00Z",
  unit: "traces",
  config_ids: ["c2"],
  questions: ["What did they ask about?"],
  // Two of the four labels have no answers yet.
  counts: { c2: { Billing: 9, Shipping: 3 } },
  answered: 12,
  project_id: "p2",
  project_name: "Shop agent",
  answer_type: "category",
  labels: ["Billing", "Shipping", "Returns", "Other"],
});

const ok = (runs) =>
  Promise.resolve({ data: { status: true, result: { runs } } });
// As the axios interceptor rejects a refused read.
const refused = (statusCode) => Promise.reject({ statusCode });
// An answer that takes a moment, so the loading state is seen first.
const later = (answer) =>
  new Promise((resolve) => setTimeout(resolve, 30)).then(answer);

let client;

function serve({ instantEval = true, recent = () => ok([]) } = {}) {
  vi.mocked(axios.get).mockImplementation((url) => {
    if (url === CAPABILITIES_URL) {
      return Promise.resolve({
        data: { features: { instant_eval: { allowed: instantEval } } },
      });
    }
    if (url === RECENT_URL) return recent();
    return Promise.reject(new Error(`Unexpected read: ${url}`));
  });
}

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const renderCard = () =>
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/ask"]}>
          <Routes>
            <Route
              path="/dashboard/insights/ask"
              element={<RecentQuestions />}
            />
            <Route
              path="/dashboard/insights/:observeId/ask"
              element={<div>run page</div>}
            />
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

const recentReads = () =>
  vi.mocked(axios.get).mock.calls.filter(([url]) => url === RECENT_URL);
const settled = (key) =>
  waitFor(() =>
    expect(["success", "error"]).toContain(client.getQueryState(key)?.status),
  );
const words = (text) => text.trim().split(/\s+/).filter(Boolean).length;

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0, gcTime: Infinity } },
  });
  vi.mocked(axios.get).mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  client.clear();
});

describe("recentAnswer", () => {
  it("gives a yes/no question's Yes share and how many it answered", () => {
    expect(recentAnswer(recentRun(row()))).toBe("62% Yes · 1,204");
  });

  it("leaves the rows Jev could not answer out of the share", () => {
    const run = recentRun(
      row({ counts: { c1: { Yes: 3, No: 1, __error__: 4 } }, answered: 8 }),
    );
    expect(recentAnswer(run)).toBe("75% Yes · 4");
  });

  it("counts every label a category question was given", () => {
    expect(recentAnswer(recentRun(CATEGORY))).toBe("4 labels · 12");
  });

  it("counts the labels answered when a category question has none saved", () => {
    const run = recentRun({ ...CATEGORY, labels: [] });
    expect(recentAnswer(run)).toBe("2 labels · 12");
  });

  it("says how far a run that is still being answered has got", () => {
    const run = recentRun(
      row({ status: "running", answered: 1204, pending: 300 }),
    );
    expect(recentAnswer(run)).toBe("1,204 so far");
  });

  it("says so when a run ended with nothing answered", () => {
    const run = recentRun(
      row({ status: "failed", counts: { c1: { __error__: 3 } }, answered: 3 }),
    );
    expect(recentAnswer(run)).toBe("No answers");
  });
});

describe("RecentQuestions", () => {
  it("reads two questions per project through the generated contract", async () => {
    serve({ recent: () => ok([row()]) });
    renderCard();
    await screen.findByRole("list", { name: "Recent questions" });
    expect(recentReads()).toHaveLength(1);
    expect(recentReads()[0][1]).toMatchObject({
      params: { per_project: 2 },
    });
  });

  it("shows each question with its project, answer and age", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    serve({ recent: () => ok([row(), CATEGORY]) });
    renderCard();
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const [first, second] = within(list).getAllByRole("link");
    expect(within(first).getByText("Was the issue resolved?")).toBeVisible();
    expect(within(first).getByText("Support bot")).toBeInTheDocument();
    expect(within(first).getByText("62% Yes · 1,204")).toBeInTheDocument();
    expect(within(first).getByText("3 h ago")).toBeInTheDocument();
    expect(within(second).getByText("What did they ask about?")).toBeVisible();
    expect(within(second).getByText("Shop agent")).toBeInTheDocument();
    expect(within(second).getByText("4 labels · 12")).toBeInTheDocument();
    expect(within(second).getByText("2 days ago")).toBeInTheDocument();
  });

  it("marks a run that is still being answered", async () => {
    serve({
      recent: () => ok([row({ status: "running", pending: 300 })]),
    });
    renderCard();
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const [link] = within(list).getAllByRole("link");
    expect(within(link).getByText("1,204 so far")).toBeInTheDocument();
    expect(within(link).getByText("Running")).toBeInTheDocument();
  });

  it("opens the run on its project's hub Ask tab", async () => {
    serve({ recent: () => ok([row(), CATEGORY]) });
    renderCard();
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const links = within(list).getAllByRole("link");
    expect(links[1]).toHaveAttribute(
      "href",
      "/dashboard/insights/p2/ask?run=t2&unit=traces",
    );
    fireEvent.click(links[0]);
    expect(screen.getByText("run page")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/insights/p1/ask?run=t1&unit=sessions",
    );
  });

  it("shows a loading state while the questions are read", async () => {
    serve({ recent: () => new Promise(() => {}) });
    renderCard();
    expect(
      await screen.findByRole("progressbar", {
        name: "Loading recent questions",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("Recent questions")).toBeInTheDocument();
  });

  it("offers a retry when the read fails", async () => {
    serve({ recent: () => refused(500) });
    renderCard();
    expect(
      await screen.findByText("Could not load recent questions"),
    ).toBeInTheDocument();
    vi.mocked(axios.get).mockClear();
    serve({ recent: () => ok([row()]) });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByRole("list", { name: "Recent questions" }),
    ).toBeInTheDocument();
    expect(recentReads()).toHaveLength(1);
  });

  it("collapses to one line when nothing has been asked", async () => {
    serve({ recent: () => ok([]) });
    renderCard();
    const line = await screen.findByText("No questions asked yet");
    const card = screen.getByRole("region", { name: "Recent questions" });
    expect(card).toContainElement(line);
    expect(within(card).queryByRole("list")).toBeNull();
    expect(words(card.textContent)).toBeLessThanOrEqual(8);
  });

  it("is hidden while the server has the list off (404)", async () => {
    serve({ recent: () => later(() => refused(404)) });
    renderCard();
    // The card shows while the list is read, then goes.
    expect(await screen.findByText("Recent questions")).toBeInTheDocument();
    await settled(RECENT_QUESTIONS_KEY);
    expect(client.getQueryState(RECENT_QUESTIONS_KEY)?.data).toEqual({
      off: true,
      runs: [],
    });
    await waitFor(() =>
      expect(screen.queryByText("Recent questions")).toBeNull(),
    );
    expect(screen.queryByText("Could not load recent questions")).toBeNull();
    // A refusal is not retried.
    expect(recentReads()).toHaveLength(1);
  });

  it("stays hidden, with no flash of the card, while the list is read again", async () => {
    serve({ recent: () => refused(404) });
    renderCard();
    await settled(RECENT_QUESTIONS_KEY);
    serve({ recent: () => later(() => refused(404)) });
    act(() => {
      client.invalidateQueries({ queryKey: RECENT_QUESTIONS_KEY });
    });
    await waitFor(() => expect(recentReads()).toHaveLength(2));
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(
      screen.queryByRole("progressbar", { name: "Loading recent questions" }),
    ).toBeNull();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByText("Recent questions")).toBeNull();
  });

  it("is hidden, and reads nothing, when Instant eval is not available", async () => {
    serve({ instantEval: false, recent: () => ok([row()]) });
    renderCard();
    await settled(CAPABILITIES_QUERY_KEY);
    // Let the card render with the answer before looking.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(recentReads()).toHaveLength(0);
  });

  it("keeps to the text budget: a short title, no caption, rows of names and numbers", async () => {
    serve({ recent: () => ok([row(), CATEGORY]) });
    renderCard();
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const card = screen.getByRole("region", { name: "Recent questions" });
    const title = within(card).getByRole("heading", {
      name: "Recent questions",
    });
    expect(words(title.textContent)).toBeLessThanOrEqual(6);
    const links = within(list).getAllByRole("link");
    // Nothing in the card but its title and its rows.
    expect(card.textContent).toBe(
      title.textContent + links.map((link) => link.textContent).join(""),
    );
    [
      ["Was the issue resolved?", links[0]],
      ["What did they ask about?", links[1]],
    ].forEach(([question, link]) => {
      const rest = link.textContent.replace(question, " ");
      expect(words(rest)).toBeLessThanOrEqual(10);
    });
  });
});
