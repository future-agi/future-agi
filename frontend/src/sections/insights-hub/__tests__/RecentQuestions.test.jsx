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
import axios from "src/utils/axios";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import RecentQuestions from "../RecentQuestions.jsx";
import {
  RECENT_QUESTIONS_KEY,
  recentAnswer,
  recentRun,
} from "../recentQuestions.js";

// The app's toast, recorded: the axios interceptor raises one for a 402.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { enqueueSnackbar } from "notistack";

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
  reads: null,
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

// The HTTP adapter: all a test fakes when its reads go through the real
// axios client, its interceptors and the generated contract.
let adapter;
let originalAdapter;
const response = (config, data, status = 200) => ({
  config,
  data,
  status,
  statusText: "",
  headers: {},
});
// The capabilities as the server sends them (CapabilitiesResponse).
const capabilities = (allowed) => ({
  deployment_flavor: "cloud_image",
  display_mode: "cloud",
  license_state: "not_applicable",
  features: {
    instant_eval: {
      display_name: "Instant eval",
      allowed,
      reason_code: allowed ? null : "PLAN_FEATURE_MISSING",
      requires_network: null,
      oss_baseline: false,
    },
  },
  experiment_run_sources: {
    workspace_id: null,
    sources: Object.fromEntries(
      ["prompt", "agent", "http", "a2a", "mcp_tool", "traces", "voice"].map(
        (kind) => [
          kind,
          {
            available: false,
            reason: "Select a workspace to create an experiment.",
          },
        ],
      ),
    ),
  },
});
// The server's refusal once Instant eval is off the plan: the shared 402
// envelope, its `error` an object.
const DENIED_MESSAGE = "This feature is not available on your current plan.";
const DENIED = {
  status: false,
  type: "entitlement_error",
  code: "ENTITLEMENT_DENIED",
  detail: DENIED_MESSAGE,
  message: DENIED_MESSAGE,
  result: DENIED_MESSAGE,
  error: {
    code: "ENTITLEMENT_DENIED",
    message: DENIED_MESSAGE,
    detail: { feature: "instant_eval" },
  },
  upgrade_required: true,
};

// Reads go over the real client, which checks each response strictly
// against the generated contract; the adapter answers the capabilities and
// passes the recent questions' request to `recent`.
function serveOverHttp(recent, { allowed = () => true } = {}) {
  vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
  adapter.mockImplementation(async (config) => {
    if (config.url === CAPABILITIES_URL) {
      return response(config, capabilities(allowed()));
    }
    if (config.url === RECENT_URL) return recent(config);
    throw new Error(`Unexpected read: ${config.url}`);
  });
}
const listed = (config, runs) =>
  response(config, { status: true, result: { runs } });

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

// `width`: the card's container, in CSS pixels.
const renderCard = ({ width } = {}) =>
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/ask"]}>
          <Routes>
            <Route
              path="/dashboard/insights/ask"
              element={
                <div style={width ? { width } : undefined}>
                  <RecentQuestions />
                </div>
              }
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
// The words a viewer reads in an element, each text node apart: textContent
// runs the last word of one cell into the first of the next.
const shownWords = (element) => {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const parts = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    parts.push(node.textContent);
  }
  return words(parts.join(" "));
};
// Under fake timers: moves the clock, letting each read land and render.
const wait = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
// Under fake timers: lets the reads under way, and what they set off, land.
const flush = async () => {
  for (let i = 0; i < 10; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    await wait(0);
  }
};
const capabilityReads = () =>
  vi.mocked(axios.get).mock.calls.filter(([url]) => url === CAPABILITIES_URL);
// What the adapter was asked for the recent questions.
const sentRecent = () =>
  adapter.mock.calls
    .map(([config]) => config)
    .filter((config) => config.url === RECENT_URL);

beforeEach(() => {
  // The real client's get, recorded; a test answers it with serve(), or
  // lets it through to the adapter.
  vi.spyOn(axios, "get");
  originalAdapter = axios.defaults.adapter;
  adapter = vi.fn(async (config) => {
    throw new Error(`Unexpected read: ${config.url}`);
  });
  axios.defaults.adapter = adapter;
  vi.mocked(enqueueSnackbar).mockClear();
  client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0, gcTime: Infinity } },
  });
});

afterEach(() => {
  client.clear();
  vi.useRealTimers();
  axios.defaults.adapter = originalAdapter;
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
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

  // The run's `answered` counts the rows every question has settled; here
  // the second question has none yet, so it is 0 beside the first
  // question's ten answers (and one row it could not answer).
  it("counts the shown question's own answers while its run is still being answered", () => {
    const run = recentRun(
      row({
        status: "running",
        config_ids: ["c1", "c2"],
        questions: ["Was the issue resolved?", "Did they ask for a refund?"],
        counts: { c1: { Yes: 6, No: 4, __error__: 1 }, c2: {} },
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
    // Through the real client: apiPath, the request check and the strict
    // response check all run, and only the adapter answers.
    serveOverHttp((config) => listed(config, [row()]));
    renderCard();
    // The first strict check in a file loads the generated contract lazily,
    // which can take over a second on a busy runner.
    await screen.findByRole(
      "list",
      { name: "Recent questions" },
      { timeout: 5000 },
    );
    expect(recentReads()).toHaveLength(1);
    expect(recentReads()[0][1]).toMatchObject({
      params: { per_project: 2 },
    });
    expect(sentRecent()).toHaveLength(1);
    expect(sentRecent()[0]).toMatchObject({
      method: "get",
      url: RECENT_URL,
      params: { per_project: 2 },
    });
  });

  it("refuses a response whose run lacks a field the contract requires", async () => {
    // Every field of the row but `reads`, which is nullable but required.
    const withoutReads = row();
    delete withoutReads.reads;
    serveOverHttp((config) => listed(config, [withoutReads]));
    renderCard();
    expect(
      await screen.findByText("Could not load recent questions"),
    ).toBeInTheDocument();
    expect(sentRecent().length).toBeGreaterThan(0);
    const { error } = client.getQueryState(RECENT_QUESTIONS_KEY);
    expect(error?.name).toBe("ApiContractValidationError");
    expect(error.details.issues.map((issue) => issue.path)).toContainEqual([
      "result",
      "runs",
      0,
      "reads",
    ]);
    expect(screen.queryByRole("list", { name: "Recent questions" })).toBeNull();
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

  it("reads a run still being answered again every five seconds, until it completes", async () => {
    vi.useFakeTimers();
    // Read first while four rows are answered, then once it has completed.
    const running = row({
      status: "running",
      counts: { c1: { Yes: 3, No: 1 } },
      answered: 4,
      pending: 1200,
    });
    let served = 0;
    serve({
      recent: () => {
        served += 1;
        return ok([served > 1 ? row() : running]);
      },
    });
    renderCard();
    await flush();
    const firstRow = () =>
      within(
        screen.getByRole("list", { name: "Recent questions" }),
      ).getAllByRole("link")[0];
    expect(recentReads()).toHaveLength(1);
    expect(within(firstRow()).getByText("4 so far")).toBeInTheDocument();
    expect(within(firstRow()).getByText("Running")).toBeInTheDocument();

    await wait(4999);
    expect(recentReads()).toHaveLength(1);
    await wait(1);
    await flush();
    expect(recentReads()).toHaveLength(2);
    // React Query hands the read to React with setTimeout(0), and on the fake
    // clock a 0 ms timer set during an advance falls due 1 ms later.
    await wait(1);
    expect(within(firstRow()).getByText("62% Yes · 1,204")).toBeInTheDocument();
    expect(within(firstRow()).queryByText("Running")).toBeNull();

    // Completed, it is not read again.
    await wait(5000);
    await wait(5000);
    expect(recentReads()).toHaveLength(2);
  });

  it("goes, and stops reading, once Instant eval is no longer on the plan (402)", async () => {
    vi.useFakeTimers();
    // A live row, so the card reads the list every five seconds, until the
    // plan changes: the next read is refused, and so is the feature.
    let onPlan = true;
    serveOverHttp(
      (config) => {
        if (onPlan) {
          return listed(config, [
            row({ status: "running", answered: 4, pending: 1200 }),
          ]);
        }
        throw { config, response: response(config, DENIED, 402) };
      },
      { allowed: () => onPlan },
    );
    renderCard();
    await flush();
    expect(
      screen.getByRole("list", { name: "Recent questions" }),
    ).toBeInTheDocument();
    expect(capabilityReads()).toHaveLength(1);

    onPlan = false;
    await wait(5000);
    // The refused read reaches React 1 ms later, as above.
    await wait(1);
    await flush();
    expect(sentRecent()).toHaveLength(2);
    // The live row read before is gone, not shown or polled for.
    expect(client.getQueryData(RECENT_QUESTIONS_KEY)).toEqual({
      off: true,
      runs: [],
    });
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(screen.queryByText("Could not load recent questions")).toBeNull();
    // The capability answer is read again, and now says no.
    expect(capabilityReads()).toHaveLength(2);
    expect(
      client.getQueryData(CAPABILITIES_QUERY_KEY)?.data?.features?.instant_eval
        ?.allowed,
    ).toBe(false);

    await wait(5000);
    await wait(5000);
    expect(sentRecent()).toHaveLength(2);
    // The upgrade notice shows once, not once a poll.
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("gives the question a line of its own on a narrow card", async () => {
    const long = row({
      project_name: "Customer support agent for the enterprise tier",
    });
    serve({ recent: () => ok([long]) });
    renderCard({ width: 320 });
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const [link] = within(list).getAllByRole("link");
    const question = within(link).getByText("Was the issue resolved?");
    const card = screen.getByRole("region", { name: "Recent questions" });
    // jsdom lays nothing out, so this reads the rules the card is given.
    const css = Array.from(document.querySelectorAll("style[data-emotion]"))
      .map((style) => style.textContent)
      .join("\n");
    const own = (el) =>
      [...el.classList]
        .filter((name) => name.startsWith("css-"))
        .map((name) => name.replace(/[^\w-]/g, "\\$&"))
        .join("|");
    // The rows follow the card's own width, not the window's.
    expect(css).toMatch(
      new RegExp(`\\.(${own(card)})\\{[^}]*container-type:inline-size`),
    );
    // Narrow: the question spans the row, the other three share a line.
    const base = (el) =>
      css.match(new RegExp(`(^|[}\\s])\\.(${own(el)})\\{[^}]*\\}`))?.[0];
    expect(base(link)).toMatch(
      /grid-template-columns:minmax\(0, ?1fr\) auto auto/,
    );
    expect(base(question)).toMatch(/grid-column:1 ?\/ ?-1/);
    // Four columns on one line only once the card is 640px wide.
    expect(css).toMatch(
      new RegExp(
        `@container \\(min-width: ?640px\\)\\{\\.(${own(link)})\\{([^}]*;)?grid-template-columns:minmax\\(0, ?1fr\\) auto 160px 96px`,
      ),
    );
    expect(css).toMatch(
      new RegExp(
        `@container \\(min-width: ?640px\\)\\{\\.(${own(question)})\\{([^}]*;)?grid-column:auto`,
      ),
    );
    expect(css).not.toMatch(
      new RegExp(`@media[^{]*\\{\\.(${own(link)})\\{[^}]*grid-template`),
    );
    // A long project name is cut short to the narrow card's line, its full
    // name kept as its title; the 160px cap is for the one-line row only.
    const chip = within(link).getByTitle(
      "Customer support agent for the enterprise tier",
    );
    expect(base(chip)).not.toMatch(/max-width:160px/);
    expect(base(chip)).toMatch(/justify-self:start/);
    expect(css).toMatch(
      new RegExp(
        `@container \\(min-width: ?640px\\)\\{\\.(${own(chip)})\\{([^}]*;)?max-width:160px`,
      ),
    );
    expect(question).toHaveAttribute("title", "Was the issue resolved?");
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

  it("says on each row which project it opens the question in", async () => {
    serve({ recent: () => ok([row(), CATEGORY]) });
    renderCard();
    const list = await screen.findByRole("list", { name: "Recent questions" });
    const links = within(list).getAllByRole("link");
    fireEvent.mouseOver(links[1]);
    expect(
      await screen.findByText("Opens this question in Shop agent"),
    ).toBeInTheDocument();
    // The tooltip describes the row; its name stays the row's own text.
    expect(links[1]).toHaveAccessibleDescription(
      "Opens this question in Shop agent",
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
    expect(shownWords(card)).toBeLessThanOrEqual(8);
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
    // The second read stays open until the test answers it.
    let answer;
    serve({
      recent: () =>
        new Promise((resolve, reject) => {
          answer = () => reject({ statusCode: 404 });
        }),
    });
    await act(async () => {
      client.invalidateQueries({ queryKey: RECENT_QUESTIONS_KEY });
    });
    // Read again, and still being read, with the fetching state rendered.
    expect(recentReads()).toHaveLength(2);
    expect(client.getQueryState(RECENT_QUESTIONS_KEY)?.fetchStatus).toBe(
      "fetching",
    );
    expect(screen.queryByText("Recent questions")).toBeNull();
    expect(
      screen.queryByRole("progressbar", { name: "Loading recent questions" }),
    ).toBeNull();
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(client.getQueryState(RECENT_QUESTIONS_KEY)?.data).toEqual({
      off: true,
      runs: [],
    });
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
    // A three-word project: its row's project, answer and age come to ten
    // words, the most a row's cells may hold besides its question.
    const atBudget = row({ project_name: "Support bot EU" });
    serve({ recent: () => ok([atBudget, CATEGORY]) });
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
    // Each cell counted apart: "Support bot EU", "62% Yes · 1,204", "3 h ago".
    const rest = (link, question) => shownWords(link) - words(question);
    expect(rest(links[0], "Was the issue resolved?")).toBe(10);
    expect(rest(links[1], "What did they ask about?")).toBeLessThanOrEqual(10);
  });
});
