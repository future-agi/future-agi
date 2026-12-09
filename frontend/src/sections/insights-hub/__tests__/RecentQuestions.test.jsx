import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { AxiosError } from "axios";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import RecentQuestions from "../RecentQuestions.jsx";
import {
  RECENT_QUESTIONS_KEY,
  recentAnswer,
  recentRun,
} from "../recentQuestions.js";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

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
  reads: "transcript",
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
  vi.spyOn(axios, "get").mockImplementation((url) => {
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

const renderCard = (element = <RecentQuestions />) =>
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/ask"]}>
          <Routes>
            <Route path="/dashboard/insights/ask" element={element} />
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
const cellWords = (cells) =>
  words(Array.from(cells, (cell) => cell.textContent).join(" "));
const originalAdapter = axios.defaults.adapter;

beforeEach(() => {
  focusManager.setFocused(true);
  client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0, gcTime: Infinity } },
  });
});

afterEach(() => {
  client.clear();
  focusManager.setFocused(undefined);
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  axios.defaults.adapter = originalAdapter;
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

  it("counts answers to the first question while another is pending", () => {
    const run = recentRun(
      row({
        status: "running",
        config_ids: ["c1", "c2"],
        questions: ["Was the issue resolved?", "Was it urgent?"],
        counts: { c1: { Yes: 7, No: 3, __error__: 1 }, c2: {} },
        answered: 0,
        pending: 1204,
      }),
    );
    expect(recentAnswer(run)).toBe("10 so far");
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
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    client.setQueryData(CAPABILITIES_QUERY_KEY, {
      data: { features: { instant_eval: { allowed: true } } },
    });
    const run = row();
    const adapter = vi.fn(async (config) => ({
      config,
      status: 200,
      data: { status: true, result: { runs: [{ ...run }] } },
    }));
    axios.defaults.adapter = adapter;
    renderCard();
    await screen.findByRole("list", { name: "Recent questions" });
    expect(adapter).toHaveBeenCalledTimes(1);
    expect(adapter.mock.calls[0][0]).toMatchObject({
      method: "get",
      url: RECENT_URL,
      params: { per_project: 2 },
    });

    delete run.reads;
    await expect(
      axios.get(endpoints.project.instantEvalRecent()),
    ).rejects.toMatchObject({
      name: "ApiContractValidationError",
      details: {
        kind: "response",
        issues: expect.arrayContaining([
          expect.objectContaining({ path: ["result", "runs", 0, "reads"] }),
        ]),
      },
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

  it("gives the question its own line on a 320px card", async () => {
    const project = "Support for international customer accounts";
    serve({ recent: () => ok([row({ project_name: project })]) });
    renderCard(
      <div style={{ width: 320 }}>
        <RecentQuestions />
      </div>,
    );
    const link = await screen.findByRole("link");
    const question = within(link).getByText("Was the issue resolved?");
    expect(within(link).getByText(project)).toBeVisible();
    expect(getComputedStyle(link).gridTemplateColumns).toMatch(
      /^minmax\(0,\s*1fr\) auto auto$/,
    );
    expect(getComputedStyle(question).gridColumn).toMatch(/^1\s*\/\s*-1$/);
    // jsdom does not lay out container queries. Check the wide-card override
    // against the rendered question's class.
    const css = Array.from(
      document.querySelectorAll("style[data-emotion]"),
      (style) => style.textContent,
    ).join("\n");
    const ownClass = Array.from(question.classList).find((name) =>
      name.startsWith("css-"),
    );
    expect(css).toMatch(
      new RegExp(
        `@container \\(min-width: ?640px\\)\\{\\.${ownClass}\\{[^}]*grid-column:auto`,
      ),
    );
  });

  it("refreshes a live count and stops polling once the run is complete", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const live = row({
      status: "running",
      counts: { c1: { Yes: 4, __error__: 1 } },
      answered: 5,
      pending: 1199,
    });
    const recent = vi
      .fn()
      .mockImplementationOnce(() => ok([live]))
      .mockImplementation(() => ok([row()]));
    serve({ recent });
    renderCard();
    expect(await screen.findByText("4 so far")).toBeVisible();
    expect(screen.getByText("Running")).toBeVisible();
    await act(() => vi.advanceTimersByTimeAsync(4999));
    expect(recent).toHaveBeenCalledTimes(1);

    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(await screen.findByText("62% Yes · 1,204")).toBeVisible();
    expect(screen.queryByText("Running")).toBeNull();
    expect(screen.queryByText("4 so far")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(5000));
    expect(recent).toHaveBeenCalledTimes(2);
  });

  it("drops live rows and refreshes capabilities when access ends", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    const reads = [];
    let allowed = true;
    axios.defaults.adapter = async (config) => {
      reads.push(config.url);
      if (config.url === CAPABILITIES_URL) {
        return {
          config,
          status: 200,
          data: {
            deployment_flavor: "cloud_image",
            display_mode: "cloud",
            license_state: "not_applicable",
            features: {
              instant_eval: {
                display_name: "Instant eval",
                allowed: true,
                reason_code: null,
                requires_network: false,
                oss_baseline: false,
              },
            },
          },
        };
      }
      if (config.url !== RECENT_URL) {
        throw new Error(`Unexpected read: ${config.url}`);
      }
      if (allowed) {
        return {
          config,
          status: 200,
          data: { status: true, result: { runs: [row({ status: "running" })] } },
        };
      }
      const message = "'instant_eval' is not available. Upgrade your plan.";
      const code = "ENTITLEMENT_DENIED";
      const data = {
        status: false,
        type: "entitlement_error",
        code,
        detail: message,
        message,
        result: message,
        attr: "feature",
        details: { feature: ["instant_eval"] },
        error: { code, message, detail: { feature: "instant_eval" } },
        upgrade_required: true,
        upgrade_cta: { text: "Upgrade", plan: "boost" },
      };
      throw new AxiosError(
        "Request failed with status code 402",
        AxiosError.ERR_BAD_REQUEST,
        config,
        null,
        { config, status: 402, data },
      );
    };
    renderCard();
    expect(await screen.findByText("Running")).toBeVisible();

    allowed = false;
    await act(() => vi.advanceTimersByTimeAsync(5000));
    await waitFor(() =>
      expect(screen.queryByText("Recent questions")).toBeNull(),
    );
    expect(client.getQueryData(RECENT_QUESTIONS_KEY)).toEqual({
      off: true,
      runs: [],
    });
    await act(() => vi.advanceTimersByTimeAsync(5000));
    expect(reads).toEqual([
      CAPABILITIES_URL,
      RECENT_URL,
      RECENT_URL,
      CAPABILITIES_URL,
    ]);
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
    expect(cellWords(card.children)).toBeLessThanOrEqual(8);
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
    let rejectRead;
    const pending = new Promise((_, reject) => {
      rejectRead = reject;
    });
    const recent = vi
      .fn()
      .mockImplementationOnce(() => refused(404))
      .mockReturnValue(pending);
    serve({ recent });
    renderCard();
    await settled(RECENT_QUESTIONS_KEY);
    await waitFor(() =>
      expect(screen.queryByText("Recent questions")).toBeNull(),
    );

    let revalidation;
    await act(async () => {
      revalidation = client.invalidateQueries({ queryKey: RECENT_QUESTIONS_KEY });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(recentReads()).toHaveLength(2);
    expect(client.getQueryState(RECENT_QUESTIONS_KEY).fetchStatus).toBe("fetching");
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(
      screen.queryByRole("progressbar", { name: "Loading recent questions" }),
    ).toBeNull();
    await act(async () => {
      rejectRead({ statusCode: 404 });
      await revalidation;
    });
    expect(client.isFetching()).toBe(0);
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
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    serve({
      recent: () => ok([row({ project_name: "Customer support bot" }), CATEGORY]),
    });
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
    const counts = links.map((link) => cellWords([...link.children].slice(1)));
    expect(counts[0]).toBe(10);
    expect(Math.max(...counts)).toBeLessThanOrEqual(10);
  });
});
