import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveDashboard from "../LiveDashboard";
import { createLiveCohorts } from "../liveCohort";

// The live Topics page on a project sorted with a model: its reads, what it
// keeps on screen while a newer window loads or a refresh fails, and its
// status line. Only the page's own reads answer.

const state = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, post: state.post, put: state.put },
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/sections/projects/Insights/insightsApi", () => ({
  useInsightsConfigs: () => ({ data: [], isSuccess: true }),
}));
vi.mock("../../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
}));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: true }),
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  useTraceFilterProperties: () => ({ data: [] }),
  PropertyPicker: () => null,
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({ palette: palette("light"), typography });
const ok = (result) => Promise.resolve({ data: { status: true, result } });
const fail = () => Promise.reject({ statusCode: 503 });
const never = () => new Promise(() => {});
// Lets a failed read settle into the page.
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

const MEASURE = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const REFUNDS = {
  id: "refunds",
  lens: "want",
  name: "Refunds",
  sessions: 508,
  users: 11,
  measure: { value: 0.61, previous: 0.92, delta: -0.31, significant: true },
  outcomes: {
    resolved: 310,
    partial: 0,
    escalated: 8,
    unresolved: 190,
    unclear: 0,
  },
  sparkline: [
    { date: "2026-12-12", value: 70 },
    { date: "2026-12-13", value: 72 },
  ],
  chips: [],
};
const DROP = {
  id: "c1",
  kind: "regression",
  topic_id: "refunds",
  title: "Refunds dropped",
  tooltip: "Resolution rate 92% to 61% this week.",
  value: { now: 0.61, before: 0.92, unit: "pct", delta: -0.31 },
  goal: 0.9,
  chip: "got_worse",
  series: [
    { date: "2026-12-12", value: 0.62, sessions: 70 },
    { date: "2026-12-13", value: 0.61, sessions: 72 },
  ],
  marker: null,
  action: { id: "simulate_fix", label: "Simulate fix" },
  why: null,
  filtered_note: null,
};
const overviewOf = (topics = [REFUNDS], totals = {}) => ({
  topics,
  measure: MEASURE,
  compare: { label: "Previous 7 days" },
  totals: { sessions: 508, matched_sessions: 508, ...totals },
});

// The answer to each read, by the last part of its path; a read nothing
// answers fails.
let answers;
let reads;
const readsOf = (kind) =>
  reads.filter((url) => url.endsWith(`/${kind}/`)).length;
const serve = (next) => {
  answers = {
    measures: () =>
      ok({ groups: [{ items: [MEASURE] }], default: "resolution_rate" }),
    overview: () => ok(overviewOf()),
    changes: () => ok({ hero_id: "c1", cards: [DROP] }),
    ...next,
  };
};

const configOf = (patch = {}) => ({
  project_id: "one",
  status: "live",
  enabled: true,
  reading_mode: "model",
  coverage_rate: 1,
  lenses: [{ id: "want", name: "What users want" }],
  coverage: { sessions_sorted: 508, sessions_total: 1200 },
  ...patch,
});

// Where the page sent the person: any address but the page's own.
function Landed() {
  const { pathname, search } = useLocation();
  return <output data-testid="landed">{`${pathname}${search}`}</output>;
}
const landed = async () => (await screen.findByTestId("landed")).textContent;

const newClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });

// Pass one client to two setups to open the page again in the same app.
const setup = ({
  entry = "/",
  config,
  liveCohorts,
  client = newClient(),
} = {}) => {
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route element={<Outlet context={{ liveCohorts }} />}>
              <Route
                path="/"
                element={
                  <LiveDashboard
                    projectId="one"
                    config={configOf(config)}
                    canWrite
                    onSettings={vi.fn()}
                    onRefresh={vi.fn()}
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const table = () =>
  screen.findAllByRole("link", { name: /^Refunds/ }, { timeout: 8000 });
const lead = (name) =>
  screen.findByRole("heading", { name }, { timeout: 8000 });
const attention = () =>
  screen.getByRole("region", { name: "Worth your attention" });
const refresh = () => {
  fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Refresh" }));
};

beforeEach(() => {
  reads = [];
  serve();
  state.get.mockReset().mockImplementation((url) => {
    reads.push(url);
    const kind = url.split("/").filter(Boolean).pop();
    return answers[kind] ? answers[kind]() : fail();
  });
  state.post.mockReset();
  state.put.mockReset();
});

describe("Live Topics reads", () => {
  it("reads what changed beside the topics, not after them", async () => {
    serve({ overview: never });
    setup();
    await waitFor(() => expect(readsOf("changes")).toBe(1));
    expect(readsOf("overview")).toBe(1);
  });

  it("keeps the topics on screen while a newer window loads", async () => {
    setup();
    await table();
    expect(await lead("Refunds dropped")).toBeVisible();
    serve({ overview: never, changes: never });
    refresh();
    await waitFor(() => expect(readsOf("overview")).toBe(2));
    expect(screen.queryByLabelText("Loading topics")).toBeNull();
    expect(
      screen.getAllByRole("link", { name: /^Refunds/ }).length,
    ).toBeGreaterThan(0);
    expect(
      screen.getByRole("heading", { name: "Refunds dropped" }),
    ).toBeVisible();
  });

  it("keeps the topics read before when a refresh fails, with a retry", async () => {
    setup();
    await table();
    serve({ overview: fail });
    refresh();
    expect(await screen.findByText(/Couldn't refresh/)).toBeVisible();
    expect(screen.queryByText("Could not read live topics")).toBeNull();
    expect(
      screen.getAllByRole("link", { name: /^Refunds/ }).length,
    ).toBeGreaterThan(0);
    serve();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByText(/Couldn't refresh/)).toBeNull(),
    );
  });

  it("says a refresh failed when the topics read before were none", async () => {
    serve({ overview: () => ok(overviewOf([])) });
    setup();
    expect(
      await screen.findByText("No topics in this period", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    serve({ overview: fail });
    refresh();
    expect(await screen.findByText(/Couldn't refresh/)).toBeVisible();
    expect(screen.getByText("No topics in this period")).toBeVisible();
    expect(screen.queryByText("Could not read live topics")).toBeNull();
    serve({ overview: () => ok(overviewOf([])) });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByText(/Couldn't refresh/)).toBeNull(),
    );
  });

  it("shows the error page when nothing was read for the scope, and retries", async () => {
    serve({ overview: fail });
    setup();
    expect(
      await screen.findByText("Could not read live topics", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    serve();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await table();
    expect(screen.queryByText("Could not read live topics")).toBeNull();
  });
});

describe("Worth your attention", () => {
  it("says when what changed could not be read, with a retry", async () => {
    serve({ changes: fail });
    setup();
    await table();
    expect(
      await screen.findByText("Couldn't read what changed."),
    ).toBeVisible();
    // No lead card ranked some other way.
    expect(within(attention()).queryByRole("heading", { level: 3 })).toBeNull();
    serve();
    fireEvent.click(within(attention()).getByRole("button", { name: "Retry" }));
    expect(await lead("Refunds dropped")).toBeVisible();
    expect(screen.queryByText("Couldn't read what changed.")).toBeNull();
  });

  it("keeps the cards read before when a later read of them fails", async () => {
    setup();
    await table();
    expect(await lead("Refunds dropped")).toBeVisible();
    serve({ changes: fail });
    refresh();
    // The first read, then the newer window's read and its one retry.
    await waitFor(() => expect(readsOf("changes")).toBe(3));
    await settle();
    expect(
      screen.getByRole("heading", { name: "Refunds dropped" }),
    ).toBeVisible();
    expect(screen.queryByText("Couldn't read what changed.")).toBeNull();
  });

  it("offers to explain the lead's change when it shows one", async () => {
    setup();
    await lead("Refunds dropped");
    // No explanation is saved for this window: the card starts one.
    expect(
      within(attention()).getByRole("button", { name: "Explain this change" }),
    ).toBeVisible();
    expect(
      within(attention()).queryByRole("button", { name: /^Why it/ }),
    ).toBeNull();
  });

  it("names the drop when an explanation is saved for this window", async () => {
    const explained = {
      ...DROP,
      why: { explanation_id: "e1", clickable: true },
    };
    serve({ changes: () => ok({ hero_id: "c1", cards: [explained] }) });
    setup();
    await lead("Refunds dropped");
    expect(
      within(attention()).getByRole("button", { name: "Why it dropped" }),
    ).toBeVisible();
  });

  it("opens an improvement's saved explanation, named as an improvement", async () => {
    const rose = {
      ...REFUNDS,
      measure: { value: 0.92, previous: 0.61, delta: 0.31, significant: true },
      why: { explanation_id: "e1", clickable: true },
    };
    serve({
      overview: () => ok(overviewOf([rose])),
      changes: () => ok({ hero_id: null, cards: [] }),
    });
    setup();
    await lead(/^Refunds/);
    expect(
      within(attention()).queryByRole("button", { name: "Why it rose" }),
    ).toBeNull();
    fireEvent.click(
      within(attention()).getByRole("button", { name: "Why it improved" }),
    );
    expect(await landed()).toBe("/dashboard/insights/one/reports/why/e1");
  });

  it("starts an explanation under any filter, even one the server's note leaves out", async () => {
    const liveCohorts = createLiveCohorts("one", "ws");
    const cohort = liveCohorts.save([
      {
        field: "duration",
        fieldType: "number",
        apiColType: "SYSTEM_METRIC",
        operator: "greater_than",
        value: "60",
      },
    ]);
    const explained = {
      ...DROP,
      why: { explanation_id: "e1", clickable: true },
    };
    // The overview carries no filters_note, as for a filter on dates only.
    serve({ changes: () => ok({ hero_id: "c1", cards: [explained] }) });
    setup({ entry: `/?cohort=${cohort}`, liveCohorts });
    await lead("Refunds dropped");
    expect(
      within(attention()).queryByRole("button", { name: /^Why it/ }),
    ).toBeNull();
    fireEvent.click(
      within(attention()).getByRole("button", { name: "Explain this change" }),
    );
    const sent = new URL(await landed(), "http://localhost");
    expect(sent.pathname).toBe("/dashboard/insights/one/topics/want/refunds");
    expect(sent.searchParams.get("action")).toBe("why");
  });

  // The lead card's explain button, whatever its wording ("Why it dropped",
  // "Explain this change").
  const explain = { name: /^(Why it|Explain)/ };
  const noExplanation = () => {
    const card = attention();
    expect(
      within(card).getByRole("button", { name: "Open topic" }),
    ).toBeVisible();
    expect(within(card).queryByRole("button", explain)).toBeNull();
  };
  // A change under 5 points on a rate draws no change on the card, so the
  // card offers nothing to explain.
  const dip = {
    ...REFUNDS,
    measure: { value: 0.61, previous: 0.63, delta: -0.02, significant: true },
  };

  it("offers no explanation on a lead card that shows no change", async () => {
    const nurse = {
      ...REFUNDS,
      id: "nurse",
      name: "Speak to a nurse",
      measure: { value: 0.2, previous: null, delta: null },
    };
    const worstOnEnglish = {
      ...DROP,
      kind: "concentration",
      topic_id: "nurse",
      title: "Speak to a nurse: worst on English",
      value: { now: 0.2, before: null, unit: "pct", delta: -0.11 },
      goal: null,
    };
    serve({
      overview: () => ok(overviewOf([nurse])),
      changes: () => ok({ hero_id: "c1", cards: [worstOnEnglish] }),
    });
    setup();
    // The hero may lead with the topic's name or with the server's title
    // ("Speak to a nurse: worst on English"); either starts with the name.
    expect(await lead(/^Speak to a nurse/)).toBeVisible();
    noExplanation();
  });

  it("offers no explanation on a lead whose change is too small to show", async () => {
    const small = {
      ...DROP,
      title: "Refunds dipped",
      value: { now: 0.61, before: 0.63, unit: "pct", delta: -0.02 },
    };
    serve({
      overview: () => ok(overviewOf([dip])),
      changes: () => ok({ hero_id: "c1", cards: [small] }),
    });
    setup();
    expect(await lead("Refunds dipped")).toBeVisible();
    noExplanation();
  });

  // No server card matches a row shown: the card picks its own lead.
  it("offers to explain a change on a lead picked with no server card", async () => {
    serve({ changes: () => ok({ hero_id: null, cards: [] }) });
    setup();
    expect(await lead(/^Refunds/)).toBeVisible();
    expect(within(attention()).getByRole("button", explain)).toBeVisible();
  });

  it("offers no explanation on a lead picked with no server card and a small change", async () => {
    serve({
      overview: () => ok(overviewOf([dip])),
      changes: () => ok({ hero_id: null, cards: [] }),
    });
    setup();
    expect(await lead(/^Refunds/)).toBeVisible();
    noExplanation();
  });
});

describe("the status line", () => {
  const status = () => screen.getByTestId("topics-status");

  it("shortens a count past 100k to whole thousands", async () => {
    setup({ config: { coverage: { sessions_sorted: 184230 } } });
    await table();
    expect(status()).toHaveTextContent(/^184k sessions$/);
  });

  it("counts the chosen period's sessions once they are read", async () => {
    const month = overviewOf([REFUNDS], {
      sessions: 380000,
      matched_sessions: 380000,
    });
    serve({ overview: () => ok(month) });
    setup({
      entry: "/?days=30",
      config: {
        coverage: { sessions_sorted: 184230, sessions_total: 190000 },
      },
    });
    await waitFor(() => expect(status()).toHaveTextContent(/^380k sessions$/), {
      timeout: 8000,
    });
    expect(status()).toHaveAccessibleDescription(
      /380,000 sessions in Past 30D/,
    );
  });

  it("says the count is the last 7 days until another period is read", async () => {
    serve({ overview: never });
    setup({
      entry: "/?days=30",
      config: { coverage: { sessions_sorted: 184230 } },
    });
    await waitFor(() => expect(readsOf("overview")).toBe(1));
    expect(status()).toHaveTextContent(/^184k sessions · last 7 days$/);
  });

  it("counts the sessions that match the filters", async () => {
    const liveCohorts = createLiveCohorts("one", "ws");
    const cohort = liveCohorts.save([
      {
        field: "duration",
        fieldType: "number",
        apiColType: "SYSTEM_METRIC",
        operator: "greater_than",
        value: "60",
      },
    ]);
    const none = overviewOf([], { sessions: 184230, matched_sessions: 0 });
    serve({ overview: () => ok(none) });
    setup({
      entry: `/?cohort=${cohort}`,
      liveCohorts,
      config: { coverage: { sessions_sorted: 184230 } },
    });
    await waitFor(
      () =>
        expect(status()).toHaveTextContent(/^Filtered · 0 of 184k sessions$/),
      { timeout: 8000 },
    );
    expect(status()).toHaveAccessibleDescription(
      /0 of 184,230 sessions in Past 7D match the filters/,
    );
  });

  it("spells the filters out and says how a session matches", async () => {
    const liveCohorts = createLiveCohorts("one", "ws");
    const cohort = liveCohorts.save([
      {
        field: "model",
        fieldName: "Model",
        fieldType: "string",
        apiColType: "SYSTEM_METRIC",
        operator: "in",
        value: ["gpt-5.1-mini"],
      },
    ]);
    const some = {
      ...overviewOf([REFUNDS], { sessions: 8410, matched_sessions: 508 }),
      filters_note: "Model is gpt-5.1-mini",
    };
    serve({ overview: () => ok(some) });
    setup({ entry: `/?cohort=${cohort}`, liveCohorts });
    await waitFor(
      () =>
        expect(status()).toHaveAccessibleDescription(
          /508 of 8,410 sessions in Past 7D match the filters: Model is gpt-5\.1-mini\. A session matches if any call in it matches\./,
        ),
      { timeout: 8000 },
    );
    // The applied filter shows as a chip under the toolbar.
    const chips = screen.getByTestId("topics-filter-chips");
    expect(within(chips).getByText("gpt-5.1-mini")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Filter · 1 applied" }),
    ).toBeVisible();
  });
});

describe("the toolbar and the Explore strip", () => {
  it("names the window the server compared with", async () => {
    const compared = {
      ...overviewOf(),
      compare: { mode: "prev7", label: "Same day last week" },
    };
    serve({ overview: () => ok(compared) });
    setup({ entry: "/?days=1" });
    await table();
    expect(
      screen.getByRole("button", { name: "Compare: Same day last week" }),
    ).toBeVisible();
  });

  it("colours What moved by the measure's direction", async () => {
    setup();
    await table();
    const moved = screen.getByTitle("Change in the selected measure");
    expect(moved.querySelector("rect[data-tone]")).toHaveAttribute(
      "data-tone",
      "worse",
    );
  });

  it("keeps the strip under the map, with Map marked, and a way back", async () => {
    serve({
      map: () =>
        ok({
          meta: {
            state: "no_layout",
            reason: "no_vectors",
            layout_queued: false,
          },
          points: [],
          clusters: [],
        }),
    });
    setup({
      entry: "/?view=map",
      config: {
        lenses: [
          { id: "want", name: "What users want" },
          { id: "did", name: "What the AI did", map_only: true },
        ],
      },
    });
    expect(
      await screen.findByText(
        "No embeddings for these sessions, so the map can't be drawn.",
        undefined,
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(screen.getByRole("heading", { name: "Explore" })).toBeVisible();
    const mapTile = () =>
      screen.getByTitle("Explore conversation similarities");
    expect(mapTile()).toHaveAttribute("aria-current", "true");
    fireEvent.click(screen.getByRole("button", { name: "Back to topics" }));
    await table();
    expect(mapTile()).not.toHaveAttribute("aria-current");
  });
});

describe("a scope with no sessions", () => {
  const idle = { ...REFUNDS, sessions: 0 };

  it("says so rather than list every topic at 0", async () => {
    serve({ overview: () => ok(overviewOf([idle])) });
    setup();
    expect(
      await screen.findByText("No sessions in this period", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    expect(screen.queryByRole("link", { name: /^Refunds/ })).toBeNull();
  });

  // The design changed this state: a card with a filter icon, the filters
  // in words on its title, Edit filters and Clear filters.
  it("says no sessions match the filters, with ways to edit or clear them", async () => {
    const liveCohorts = createLiveCohorts("one", "ws");
    const cohort = liveCohorts.save([
      {
        field: "duration",
        fieldType: "number",
        apiColType: "SYSTEM_METRIC",
        operator: "greater_than",
        value: "60",
      },
    ]);
    serve({
      overview: () =>
        ok({
          ...overviewOf([idle], { matched_sessions: 0 }),
          filters_note: "Duration over 60",
        }),
    });
    setup({ entry: `/?cohort=${cohort}`, liveCohorts });
    const title = await screen.findByText("No matching sessions", undefined, {
      timeout: 8000,
    });
    expect(title).toHaveAttribute("title", "Duration over 60");
    const empty = within(title.closest('[role="status"]'));
    expect(empty.getByRole("button", { name: "Edit filters" })).toBeVisible();
    expect(empty.getByRole("button", { name: "Clear filters" })).toBeVisible();
    expect(screen.queryByRole("link", { name: /^Refunds/ })).toBeNull();
  });
});

// Last in the file: these pages read windows ahead of the real clock, which
// the page keeps for its next opening.
describe("Opening Topics again", () => {
  const realNow = Date.now;
  let clock = null;
  // Moves the page's clock ahead of the real one by `ms`.
  const ahead = (ms) => {
    clock ??= vi.spyOn(Date, "now");
    clock.mockImplementation(() => realNow() + ms);
  };

  afterEach(() => {
    clock?.mockRestore();
    clock = null;
  });

  it("shows the topics it showed before at once while a newer window loads", async () => {
    const client = newClient();
    const first = setup({ client });
    await table();
    expect(await lead("Refunds dropped")).toBeVisible();
    first.unmount();
    // Back five minutes later: a newer window, which takes a while to read.
    ahead(5 * 60000);
    serve({ overview: never, changes: never });
    setup({ client });
    await waitFor(() => expect(readsOf("overview")).toBe(2));
    expect(screen.queryByLabelText("Loading topics")).toBeNull();
    expect(
      screen.getAllByRole("link", { name: /^Refunds/ }).length,
    ).toBeGreaterThan(0);
    expect(
      screen.getByRole("heading", { name: "Refunds dropped" }),
    ).toBeVisible();
  });

  it("waits with a skeleton for a period it has not read", async () => {
    const client = newClient();
    const first = setup({ client });
    await table();
    first.unmount();
    serve({ overview: never, changes: never });
    setup({ client, entry: "/?days=30" });
    await waitFor(() => expect(readsOf("overview")).toBe(2));
    expect(screen.getByLabelText("Loading topics")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Refunds/ })).toBeNull();
  });
});
