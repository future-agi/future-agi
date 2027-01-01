import React from "react";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  act,
  cleanup,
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
import { enqueueSnackbar } from "notistack";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveDashboard from "../LiveDashboard";
import { createLiveCohorts } from "../liveCohort";
import { landingReads } from "../earlyOverviewRead";
import { liveReadKey } from "../liveApi";
import { openingWindow } from "../liveModel";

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
  readQuery: vi.fn(),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
// An environment can replay a topic's cases: the cards offer Simulate fix.
vi.mock("../../topic/loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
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
// The changes pill's summary: none, unless a test gives one.
const pill = vi.hoisted(() => ({ summary: null }));
vi.mock("../../../why/whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangesSummary: () => ({ summary: pill.summary }),
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", async () => {
  const { default: PropTypes } = await import("prop-types");
  // Split by's picker: one button that picks its first property.
  const PropertyPicker = ({ properties, onSelect }) => (
    <button type="button" onClick={() => onSelect(properties[0])}>
      Pick a split
    </button>
  );
  PropertyPicker.propTypes = {
    properties: PropTypes.array,
    onSelect: PropTypes.func,
  };
  return {
    useTraceFilterProperties: () => ({ data: [] }),
    PropertyPicker,
    default: () => null,
  };
});
// New topics (Review): its add or merge toast's Open topic, for a topic of
// What users want and for one of the grouping on screen.
vi.mock("../customize/ReviewDrawer", async () => {
  const { default: PropTypes } = await import("prop-types");
  const ReviewDrawer = ({ onOpenTopic }) => (
    <>
      <button type="button" onClick={() => onOpenTopic("refunds", "want")}>
        Open a want topic
      </button>
      <button type="button" onClick={() => onOpenTopic("spanish", "lang")}>
        Open a lang topic
      </button>
    </>
  );
  ReviewDrawer.propTypes = { onOpenTopic: PropTypes.func };
  return { default: ReviewDrawer };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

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
// A grouping someone added, still on its first sort.
const youngConfig = {
  lenses: [
    { id: "want", name: "What users want", builtin: true },
    {
      id: "lang",
      name: "Language",
      builtin: false,
      sorting: { done: 10, total: 100 },
    },
  ],
};
// Split by's answer: Refunds by the picked property's values.
const SPLIT = {
  property: { key: "model", label: "Model", kind: "enum" },
  note: null,
  sessions_total: 508,
  values: [
    { v: "a", label: "a", sessions: 300 },
    { v: "b", label: "b", sessions: 208 },
  ],
  rows: [
    {
      topic_id: "refunds",
      sessions: 508,
      value: 0.61,
      gap_label: "↓39",
      quiet: false,
      cells: [
        { v: "a", sessions: 300, value: 0.45, worse: true },
        { v: "b", sessions: 208, value: 0.84 },
      ],
    },
  ],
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
let lastClient;
const setup = ({
  entry = "/",
  config,
  liveCohorts,
  client = newClient(),
} = {}) => {
  lastClient = client;
  return render(page({ entry, config, liveCohorts, client }));
};
// The page as setup renders it, to render again with a new config.
function page({ entry = "/", config, liveCohorts, client }) {
  return (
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
    </QueryClientProvider>
  );
}

const table = () =>
  screen.findAllByRole("link", { name: /^Refunds/ }, { timeout: 8000 });
const lead = (name) =>
  screen.findByRole("heading", { name }, { timeout: 8000 });
const attention = () =>
  screen.getByRole("region", { name: "Worth your attention" });
// The design's ⋯ has no Refresh: the page reads its topics and what changed
// again on its own (Auto refresh), as this does.
const refresh = () => {
  act(() => {
    for (const kind of ["overview", "changes"])
      lastClient.invalidateQueries({ queryKey: ["topics", "one", kind] });
  });
};

// The map is a lazy chunk (the map, its plot and layout): loaded cold, as
// when the map's test runs alone, its import alone outlasts a test's wait
// for the page. Loaded once here, a test times what the page does.
beforeAll(async () => {
  await import("../LiveMap");
}, 60000);

beforeEach(() => {
  pill.summary = null;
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
  // The hub starts the landing's reads as it opens (earlyOverviewRead), on
  // the keys this page reads under: a page that finds them held reads
  // none of them again. A key that drifted would read each twice.
  it("reads nothing the hub's early reads already hold", async () => {
    const client = newClient();
    const early = landingReads({
      projectId: "one",
      config: configOf(),
      lens: null,
      withWhy: true,
      now: openingWindow("one"),
    });
    const held = {
      measures: { groups: [{ items: [MEASURE] }], default: "resolution_rate" },
      overview: overviewOf(),
      changes: { hero_id: "c1", cards: [DROP] },
    };
    for (const [kind, params] of early)
      client.setQueryData(liveReadKey(kind, params), held[kind]);
    setup({ client });
    await table();
    expect(await lead("Refunds dropped")).toBeVisible();
    expect(readsOf("measures")).toBe(0);
    expect(readsOf("overview")).toBe(0);
    expect(readsOf("changes")).toBe(0);
  });

  it("reads what changed beside the topics, not after them", async () => {
    serve({ overview: never });
    setup();
    await waitFor(() => expect(readsOf("changes")).toBe(1));
    expect(readsOf("overview")).toBe(1);
  });

  it("keeps the topics on screen while they are read again", async () => {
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

  it("marks the topic's row in the list while its card is under the pointer", async () => {
    const { container } = setup();
    await table();
    const card = (await lead("Refunds dropped")).closest(
      "[data-card-topic='refunds']",
    );
    const row = () => container.querySelector("[data-topic-row='refunds']");
    expect(row()).not.toHaveAttribute("data-highlighted");
    fireEvent.mouseEnter(card);
    expect(row()).toHaveAttribute("data-highlighted", "true");
    fireEvent.mouseLeave(card);
    expect(row()).not.toHaveAttribute("data-highlighted");
  });

  // A tap, or a click with no hover before it, brings the pointer onto the
  // card as it presses the ⋯: the card's hover marks its row and the page
  // draws again under the press. The ⋯ must stay the same button, or the
  // click lands on one that is gone and the menu never opens.
  it("opens a side card's ⋯ on a click that brings the pointer with it", async () => {
    const address = {
      ...REFUNDS,
      id: "address",
      name: "Change delivery address",
      sessions: 340,
    };
    const unmet = {
      ...DROP,
      id: "c2",
      kind: "unmet",
      topic_id: "address",
      title: "Change delivery address",
      tooltip: "Users ask for it, but the agent has no tool that can do it.",
      goal: null,
      chip: "no_tool",
      action: { id: "copy_request", label: "Open topic" },
    };
    serve({
      overview: () => ok(overviewOf([REFUNDS, address])),
      changes: () => ok({ hero_id: "c1", cards: [DROP, unmet] }),
    });
    const { container } = setup();
    await lead("Refunds dropped");
    const name = "Change delivery address actions";
    const more = within(attention()).getByRole("button", { name });
    fireEvent.mouseEnter(more.closest("[data-card-topic='address']"));
    expect(
      container.querySelector("[data-topic-row='address']"),
    ).toHaveAttribute("data-highlighted", "true");
    const pressed = within(attention()).getByRole("button", { name });
    expect(pressed).toBe(more);
    fireEvent.click(pressed);
    expect(
      await screen.findByRole("menuitem", { name: "Copy feature request" }),
    ).toBeVisible();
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
    // The server's lead is a topic that grew, whose number improved.
    const grew = {
      ...DROP,
      kind: "grew",
      chip: "grew",
      title: "Refunds grew",
      value: { now: 0.92, before: 0.61, unit: "pct", delta: 0.31 },
    };
    serve({
      overview: () => ok(overviewOf([rose])),
      changes: () => ok({ hero_id: "c1", cards: [grew] }),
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

  it("opens the saved explanation unfiltered under any filter, even one the server's note leaves out", async () => {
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
    // As the design's hero: the explanation worked out on every session,
    // which says the filters are not applied there.
    fireEvent.click(
      within(attention()).getByRole("button", { name: "Why (unfiltered)" }),
    );
    expect(await landed()).toBe("/dashboard/insights/one/reports/why/e1");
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

  // The server found no story: the page invents no lead and shows no
  // Worth your attention at all.
  it("shows no lead when the server has no card", async () => {
    serve({
      overview: () => ok(overviewOf([dip])),
      changes: () => ok({ hero_id: null, cards: [] }),
    });
    setup();
    await table();
    await waitFor(() => expect(readsOf("changes")).toBe(1));
    expect(
      screen.queryByRole("region", { name: "Worth your attention" }),
    ).toBeNull();
  });
});

describe("a row's Explain in Insights", () => {
  const explain = async () => {
    await table();
    const [button] = screen.getAllByRole("button", { name: "Refunds actions" });
    fireEvent.click(button);
    fireEvent.click(
      screen.getByRole("menuitem", { name: /^Explain in Insights/ }),
    );
  };

  it("hands the topic's newest sessions straight to a new report", async () => {
    serve({
      units: () =>
        ok({ unit: "sessions", unit_ids: ["u1", "u2"], truncated: true }),
    });
    setup();
    await explain();
    const sent = new URL(await landed(), "http://localhost");
    // A new report, without opening the topic's page first.
    expect(sent.pathname).toBe("/dashboard/insights/one/reports");
    const seed = readHandoff(sent.searchParams.get("seed"));
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed.label).toBe("Refunds · newest of 508");
    expect(seed.question).toBe("Why is “Refunds” unresolved?");
    expect(seed.back).toMatchObject({
      label: "Back to topic",
      from: "From Topics: What users want · Refunds",
    });
    expect(seed.back.href).toContain("refunds");
    expect(seed.back.href).not.toContain("action=");
    expect(readsOf("units")).toBe(1);
    expect(reads.find((url) => url.endsWith("/units/"))).toContain("refunds");
  });

  it("stays on the list when the topic has no sessions to hand over", async () => {
    serve({
      units: () => ok({ unit: "sessions", unit_ids: [], truncated: false }),
    });
    setup();
    await explain();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "No retained sessions to open.",
        { variant: "info" },
      ),
    );
    expect(screen.queryByTestId("landed")).toBeNull();
  });
});

describe("the status line", () => {
  const status = () => screen.getByTestId("topics-status");

  // The pill reads its own summary: it shows beside the status while the
  // topics are still being read.
  it("shows the changes pill before the topics arrive", async () => {
    pill.summary = { changes: 4, moved: 2, fresh: 4, seen: null, tooltip: "" };
    serve({ overview: never, changes: never });
    setup();
    const shown = await screen.findByTestId("why-changes-pill");
    expect(shown).toHaveTextContent("4 changes");
    expect(shown).toHaveAttribute(
      "href",
      "/dashboard/insights/one/reports/why",
    );
    expect(screen.getByLabelText("Loading topics")).toBeInTheDocument();
  });

  it("shortens a count past 100k to whole thousands", async () => {
    const week = overviewOf([REFUNDS], { sessions: 184230 });
    serve({ overview: () => ok(week) });
    setup({ config: { coverage: { sessions_sorted: 184230 } } });
    await table();
    expect(status()).toHaveTextContent(/^184k sessions$/);
  });

  // Topics is behind by the sessions it has not read, which no count holds.
  it("says how many of the week's sessions are not read", async () => {
    const week = overviewOf([REFUNDS], { sessions: 1024 });
    serve({ overview: () => ok(week) });
    setup({
      config: { coverage: { sessions_sorted: 1024, sessions_total: 1026 } },
    });
    await table();
    expect(status()).toHaveTextContent(/^1k sessions · 2 not read$/);
    expect(status()).toHaveAccessibleDescription(
      /^Live: 1,024 of 1,026 sessions this week counted\./,
    );
  });

  it.each([
    [null, "1,024 sessions this week counted."],
    [1024, "all 1,024 sessions this week, every one counted."],
  ])(
    "calls every one counted only of a known total (%s)",
    async (total, counted) => {
      const week = overviewOf([REFUNDS], { sessions: 1024 });
      serve({ overview: () => ok(week) });
      setup({
        config: { coverage: { sessions_sorted: 1024, sessions_total: total } },
      });
      await table();
      expect(status()).toHaveTextContent(/^1k sessions$/);
      expect(status()).toHaveAccessibleDescription(
        expect.stringMatching(`^Live: ${counted.replaceAll(".", "\\.")} `),
      );
    },
  );

  // Read by choice: the rest are not waiting to be read, and the count says
  // that it is of a share.
  it("does not call the sessions a chosen share leaves out unread", async () => {
    const week = overviewOf([REFUNDS], { sessions: 1024 });
    serve({ overview: () => ok(week) });
    setup({
      config: {
        coverage_rate: 0.1,
        coverage: { sessions_sorted: 1024, sessions_total: 10240 },
      },
    });
    await table();
    expect(status()).toHaveTextContent(/^1k of 10.2k sessions read$/);
    expect(status()).toHaveAccessibleDescription(
      /^Live: 1,024 of 10,240 sessions this week counted\..* Topics reads 10% of sessions$/,
    );
  });

  it("says what the share is of where the whole is not known", async () => {
    const week = overviewOf([REFUNDS], { sessions: 1024 });
    serve({ overview: () => ok(week) });
    setup({
      config: { coverage_rate: 0.1, coverage: { sessions_sorted: 1024 } },
    });
    await table();
    expect(status()).toHaveTextContent(/^1k sessions · 10% of sessions read$/);
  });

  // Counts under 10,000 were exact ("6,233 runs"); the design compacts
  // from 1,000 up.
  it("compacts a count from a thousand up, as the design does", async () => {
    const week = overviewOf([REFUNDS], { sessions: 6233 });
    serve({ overview: () => ok(week) });
    setup({ config: { coverage: { sessions_sorted: 6233 } } });
    await table();
    expect(status()).toHaveTextContent(/^6\.2k sessions$/);
  });

  // The line read the coverage's own week count ("183k") while the table
  // counted the read's 182,025 sessions.
  it("counts the same sessions as the table it heads", async () => {
    const week = overviewOf([REFUNDS], { sessions: 182025 });
    serve({ overview: () => ok(week) });
    setup({ config: { coverage: { sessions_sorted: 183116 } } });
    await table();
    expect(status()).toHaveTextContent(/^182k sessions$/);
  });

  // A filtered read can take a while; the line kept the unfiltered week.
  it("says the matches are being counted while the filtered read is on its way", async () => {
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
    serve({ overview: never });
    setup({
      entry: `/?cohort=${cohort}`,
      liveCohorts,
      config: { coverage: { sessions_sorted: 184230 } },
    });
    await waitFor(() => expect(readsOf("overview")).toBe(1));
    expect(status()).toHaveTextContent(/^Filtered · Counting…$/);
  });

  it("says Sorting while a grouping is sorted again, never every one counted", async () => {
    setup({
      config: {
        coverage: {
          sessions_sorted: 1857,
          sorting: { done: 52865, total: 132164, pct: 0.4 },
        },
      },
    });
    await table();
    // Beside the count (the window's, once read), never instead of it.
    expect(status()).toHaveTextContent(/^Sorting 40% · 508 sessions$/);
    expect(status()).toHaveAccessibleDescription(/^Sorting: /);
    expect(status()).not.toHaveAccessibleDescription(/every one counted/);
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
    // Both numbers compact, after "Filtered" as the design's count line
    // reads; the filters are in the tooltip.
    await waitFor(
      () =>
        expect(status()).toHaveTextContent(/^Filtered · 0 of 184k sessions$/),
      { timeout: 8000 },
    );
    expect(status()).toHaveAccessibleDescription(
      /0 of 184,230 sessions in Past 7D match the filters/,
    );
    cleanup();
    // The matches are of the share read, as the count without filters says.
    setup({
      entry: `/?cohort=${cohort}`,
      liveCohorts,
      config: { coverage_rate: 0.7, coverage: { sessions_sorted: 184230 } },
    });
    await waitFor(
      () =>
        expect(status()).toHaveTextContent(
          /^Filtered · 0 of 184k sessions · 70% of sessions read$/,
        ),
      { timeout: 8000 },
    );
  });

  it("counts the map's matching sessions on the map", async () => {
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
      map: () =>
        ok({
          meta: { state: "ok", total: 55300, matched: 758 },
          points: [],
          clusters: [],
        }),
    });
    setup({
      entry: `/?view=map&cohort=${cohort}`,
      liveCohorts,
      config: {
        coverage: { sessions_sorted: 55300 },
        lenses: [
          { id: "want", name: "What users want" },
          { id: "did", name: "What the AI did", map_only: true },
        ],
      },
    });
    await waitFor(
      () =>
        expect(status()).toHaveTextContent(
          /^Filtered · 758 of 55\.3k sessions$/,
        ),
      { timeout: 8000 },
    );
    expect(status()).toHaveAccessibleDescription(
      /758 of 55,300 sessions in Past 7D match the filters/,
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
    const moved = screen.getByTitle("What moved this week");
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
    const mapTile = () => screen.getByRole("button", { name: "Open Map" });
    expect(mapTile()).toHaveAttribute("aria-current", "true");
    fireEvent.click(screen.getByRole("button", { name: "Back to topics" }));
    await table();
    expect(mapTile()).not.toHaveAttribute("aria-current");
  });
});

describe("the toolbar's menus", () => {
  const menu = (name) => screen.getByRole("menu", { name });
  const open = (name) => fireEvent.click(screen.getByRole("button", { name }));

  it("groups View into your topics and the Explore views, each with what it shows", async () => {
    setup();
    await table();
    open("View: Outcome bars");
    const view = within(menu("View"));
    expect(
      view.getByText(
        "Pictures of the same topics; each Explore view answers one question.",
      ),
    ).toBeVisible();
    expect(view.getByText("See your topics")).toBeVisible();
    expect(view.getByText("Explore")).toBeVisible();
    expect(
      view.getByRole("menuitem", { name: /^Who is hit hardest/ }),
    ).toHaveTextContent("Ranked gaps: one group against the rest of its topic");
    expect(
      view.getByRole("menuitem", { name: /^Outcome bars/ }),
    ).toHaveTextContent("Size and how each topic ended");
    // An option is named by its label alone; its line describes it.
    expect(
      view.getByRole("menuitem", { name: "Outcome bars" }),
    ).toHaveAccessibleDescription("Size and how each topic ended");
    fireEvent.click(view.getByRole("menuitem", { name: /^What to fix first/ }));
    expect(
      await screen.findByRole("button", { name: "View: What to fix first" }),
    ).toBeVisible();
  });

  it("lists the measures by group with what each reads, and finds one by name", async () => {
    serve({
      measures: () =>
        ok({
          default: "resolution_rate",
          caption:
            "Options come from this project’s evals and span attributes.",
          groups: [
            {
              id: "builtin",
              label: "Built in",
              items: [{ ...MEASURE, hint: "Ended with what the user wanted" }],
            },
            {
              id: "behaviour",
              label: "Detected from behaviour",
              items: [
                {
                  id: "signal_reasked",
                  label: "Re-asked",
                  unit: "pct",
                  higher_is_better: false,
                  hint: "Asked the same thing again",
                },
              ],
            },
          ],
        }),
    });
    setup();
    await table();
    open("Measure: Resolution rate");
    const measures = within(menu("Measure"));
    expect(
      measures.getByText(
        "Options come from this project’s evals and span attributes.",
      ),
    ).toBeVisible();
    expect(measures.getByText(/^Does not change: New, growing/)).toBeVisible();
    expect(measures.getByText("Detected from behaviour")).toBeVisible();
    expect(
      measures.getByRole("menuitem", { name: /^Re-asked/ }),
    ).toHaveTextContent("Asked the same thing again");
    fireEvent.change(
      measures.getByRole("textbox", { name: "Search measures" }),
      {
        target: { value: "re-ask" },
      },
    );
    expect(
      measures.queryByRole("menuitem", { name: /^Resolution rate/ }),
    ).toBeNull();
    expect(measures.getByRole("menuitem", { name: /^Re-asked/ })).toBeVisible();
    expect(measures.queryByText("Built in")).toBeNull();
  });

  it("offers the releases of the last 30 days in Compare", async () => {
    const at = new Date(Date.now() - 3 * 86400000).toISOString();
    const id = "7b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d";
    serve({
      markers: () =>
        ok({ markers: [{ id, name: "Prompt v2.4", at, kind: "release" }] }),
    });
    setup();
    await table();
    open("Compare: Previous 7 days");
    const compare = within(menu("Compare"));
    const release = await compare.findByRole("menuitem", {
      name: /^Before Prompt v2.4/,
    });
    expect(release).toHaveTextContent(/Released \w{3} \d{1,2}/);
    fireEvent.click(release);
    await waitFor(() =>
      expect(
        state.get.mock.calls.some(
          ([url, config]) =>
            url.endsWith("/overview/") &&
            config.params.compare === `release:${id}`,
        ),
      ).toBe(true),
    );
  });

  it("keeps a saved order on a fresh load: the server's order, named Your order", async () => {
    serve({
      overview: () => ok(overviewOf([{ ...REFUNDS, position: 0 }])),
    });
    setup();
    await table();
    expect(
      screen.getByRole("button", { name: "Sort: Your order" }),
    ).toBeVisible();
    const sent = state.get.mock.calls
      .filter(([url]) => url.endsWith("/overview/"))
      .map(([, config]) => config.params.sort);
    expect(sent.every((sort) => sort === undefined)).toBe(true);
  });

  it("keeps Measure and Compare on Over time, saying what they leave as they are", async () => {
    setup({ entry: "/?view=time" });
    expect(
      await screen.findByRole("button", { name: "Sort: by change" }),
    ).toBeDisabled();
    // The measures are read beside the topics.
    expect(
      await screen.findByRole(
        "button",
        { name: /^Measure: / },
        { timeout: 8000 },
      ),
    ).toBeInTheDocument();
    open("Compare: Previous 7 days");
    const compare = within(menu("Compare"));
    // Previous 7 and 30 days, then None (the releases go between).
    expect(
      compare.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      expect.stringMatching(/^Previous 7 days/),
      expect.stringMatching(/^Previous 30 days/),
      expect.stringMatching(/^None/),
    ]);
  });

  it("names the sorts by the measure and the compare, and keeps Over time's order", async () => {
    setup();
    await table();
    open("Sort: Most sessions");
    const sorts = screen
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(sorts).toEqual([
      expect.stringMatching(/^Most sessions/),
      expect.stringMatching(/^Most unresolved sessions/),
      expect.stringMatching(/^Lowest resolution rate/),
      expect.stringMatching(/^Biggest drop vs last week/),
      "Name A–Z",
    ]);
    fireEvent.click(
      screen.getByRole("menuitem", { name: /^Most unresolved sessions/ }),
    );
    await waitFor(() =>
      expect(
        state.get.mock.calls.some(
          ([url, config]) =>
            url.endsWith("/overview/") && config.params.sort === "unresolved",
        ),
      ).toBe(true),
    );
    // The bars count sessions a day alone; Over time and the Table ask for
    // each topic's measure a day: the line on Over time's small charts and
    // the Table's Trend, each with the topic's release.
    const asked = () =>
      state.get.mock.calls
        .filter(([url]) => url.endsWith("/overview/"))
        .map(([, config]) => config.params.daily_measure);
    expect(asked().filter(Boolean)).toEqual([]);
    cleanup();
    setup({ entry: "/?view=time" });
    expect(
      await screen.findByRole("button", { name: "Sort: by change" }),
    ).toBeDisabled();
    await waitFor(() => expect(asked()).toContain(true));
    cleanup();
    state.get.mockClear();
    setup({ entry: "/?view=table" });
    await waitFor(() => expect(asked()).toContain(true));
  });

  it("reads cost ahead once Measure is opened, so a switch is quick", async () => {
    const COST = {
      id: "cost_per_session",
      label: "Cost per session",
      unit: "usd",
      higher_is_better: false,
    };
    serve({
      measures: () =>
        ok({
          groups: [{ items: [MEASURE, COST] }],
          default: "resolution_rate",
        }),
    });
    setup();
    await table();
    const asked = () =>
      state.get.mock.calls
        .filter(([url]) => url.endsWith("/overview/"))
        .map(([, config]) => config.params.measure);
    expect(asked()).not.toContain("cost_per_session");
    fireEvent.click(screen.getByRole("button", { name: /^Measure: / }));
    await waitFor(() => expect(asked()).toContain("cost_per_session"));
  });

  it("says when the 30 days before hold data on fewer days", async () => {
    serve({
      overview: () =>
        ok({
          ...overviewOf(),
          compare: { label: "Previous 30 days", days_with_data: 8 },
        }),
    });
    setup({ entry: "/?compare=prev30" });
    await table();
    const note =
      "Only 8 of the 30 days before have data, so counts are set against those 8 days.";
    const pill = screen.getByRole("button", { name: /^Compare: / });
    expect(pill).toHaveAttribute("title", note);
    fireEvent.click(pill);
    const menu = await screen.findByRole("menu", { name: "Compare" });
    expect(within(menu).getByText(note)).toBeInTheDocument();
  });

  it("names a Table header sort on the Sort button", async () => {
    setup({ entry: "/?view=table" });
    await table();
    const grid = screen.getByRole("table", { name: "Topics" });
    fireEvent.click(within(grid).getByRole("button", { name: "Users" }));
    expect(
      screen.getByRole("button", { name: "Sort: Users, highest first" }),
    ).toBeInTheDocument();
    fireEvent.click(within(grid).getByRole("button", { name: "Users" }));
    expect(
      screen.getByRole("button", { name: "Sort: Users, lowest first" }),
    ).toBeInTheDocument();
  });

  it("finds a topic by name, totals what matches, and says when nothing does", async () => {
    setup();
    await table();
    open("Find a topic by name");
    const box = screen.getByRole("textbox", { name: "Find a topic by name" });
    // The box opens in place, in the row's end group beside Sort.
    const end = screen.getByTestId("topics-toolbar-end");
    expect(end).toContainElement(box);
    expect(
      within(end).getByRole("button", { name: /^Sort: / }),
    ).toBeInTheDocument();
    // The open box takes the room of the status's words and the changes
    // pill, so the group keeps its row (at 1440 it wrapped to a new one).
    expect(screen.getByTestId("topics-status")).toHaveAttribute(
      "data-compact",
      "true",
    );
    expect(within(end).queryByTestId("why-changes-pill")).toBeNull();
    // As tall as the row's 28px controls: the row keeps its height (at 32
    // it grew and moved the page down 4px).
    expect(box.closest(".MuiInputBase-root")).toHaveStyle({
      height: "28px",
      minHeight: "28px",
    });
    fireEvent.change(box, { target: { value: "ref" } });
    expect(await screen.findByTestId("topics-found")).toHaveTextContent(
      "508 sessions · “ref”",
    );
    fireEvent.change(box, { target: { value: "zzz" } });
    expect(
      await screen.findByText("No topic name contains “zzz”"),
    ).toBeVisible();
    // The box's own × and the empty state's link both clear it.
    expect(
      screen.getAllByRole("button", { name: "Clear search" }),
    ).toHaveLength(2);
  });

  it("holds the Explore views back while a grouping is first sorted", async () => {
    setup({
      config: {
        lenses: [
          {
            id: "want",
            name: "What users want",
            sorting: { done: 41, total: 100 },
          },
        ],
      },
    });
    await table();
    expect(
      screen.getByText(
        "Explore views appear when this grouping finishes sorting · 41%",
      ),
    ).toBeVisible();
  });

  // QA: the line over the topics said 3% while Explore's said 2%; both
  // now show one number, rounded down.
  it("says one sort progress over the topics and in Explore", async () => {
    setup({
      config: {
        lenses: [
          {
            id: "want",
            name: "What users want",
            sorting: { done: 26, total: 1000, pct: 0.026 },
          },
        ],
      },
    });
    await table();
    expect(
      screen.getByText("What users want · Sorting 30 days · 2%"),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Explore views appear when this grouping finishes sorting · 2%",
      ),
    ).toBeVisible();
  });

  // QA: Add grouping's attribute picks came seconds after the drawer
  // opened. Opening Group by starts their read, on the drawer's key.
  it("starts Add grouping's attribute read when Group by opens", async () => {
    setup();
    await table();
    const suggests = () =>
      state.post.mock.calls.filter(([url]) => url.endsWith("/split/suggest/"));
    expect(suggests()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /^Group by/ }));
    await waitFor(() => expect(suggests()).toHaveLength(1));
    const [, body] = suggests()[0];
    expect(body.project_id).toBe("one");
    const end = Date.parse(body.end);
    expect(end % (10 * 60 * 1000)).toBe(0);
    expect(end - Date.parse(body.start)).toBe(7 * 24 * 60 * 60 * 1000);
  });

  // QA: the design's guard was not built: a topic of a grouping you added,
  // still on its first sort, says when its page opens rather than opening
  // a page with too little sorted (overview.js:1899-1903).
  it("keeps a new grouping's topic pages shut until it has a week sorted", async () => {
    enqueueSnackbar.mockClear();
    setup({
      entry: "/?lens=lang",
      config: {
        lenses: [
          { id: "want", name: "What users want", builtin: true },
          {
            id: "lang",
            name: "Language",
            builtin: false,
            sorting: { done: 10, total: 100 },
          },
        ],
      },
    });
    const [row] = await table();
    fireEvent.click(row);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Topic pages for Language open once this grouping has a full week of data.",
      { variant: "info" },
    );
    expect(screen.queryByTestId("landed")).toBeNull();
  });

  // Review: only the new grouping's own topics wait; a topic of another
  // grouping opens (overview.js:1899-1903 guards the derived lens only).
  it("opens another grouping's topic from New topics while one is first sorted", async () => {
    enqueueSnackbar.mockClear();
    setup({ entry: "/?lens=lang", config: youngConfig });
    await table();
    const review = () => {
      fireEvent.click(
        screen.getByRole("button", { name: "More topic actions" }),
      );
      fireEvent.click(screen.getByRole("menuitem", { name: "New topics" }));
    };
    review();
    fireEvent.click(screen.getByRole("button", { name: "Open a lang topic" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Topic pages for Language open once this grouping has a full week of data.",
      { variant: "info" },
    );
    expect(screen.queryByTestId("landed")).toBeNull();
    enqueueSnackbar.mockClear();
    review();
    fireEvent.click(screen.getByRole("button", { name: "Open a want topic" }));
    expect(await landed()).toMatch(/\/topics\/want\/refunds\?/);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  // A split's tiles and dot rows link to topic pages too: they wait the
  // same way.
  it("keeps a new grouping's topic pages shut from the Split view", async () => {
    enqueueSnackbar.mockClear();
    state.post.mockImplementation((url) =>
      url.endsWith("/topics/split/") ? ok(SPLIT) : fail(),
    );
    setup({ entry: "/?lens=lang", config: youngConfig });
    await table();
    fireEvent.click(
      await screen.findByRole(
        "button",
        { name: /^Split by: / },
        { timeout: 8000 },
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Pick a split" }));
    const view = await screen.findByRole(
      "region",
      { name: "Split view" },
      { timeout: 8000 },
    );
    const [link] = within(view).getAllByRole("link");
    expect(link).toHaveAttribute("href", expect.stringMatching(/\/topics\//));
    fireEvent.click(link);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Topic pages for Language open once this grouping has a full week of data.",
      { variant: "info" },
    );
    expect(screen.queryByTestId("landed")).toBeNull();
  });

  it("keeps Split by on Who is hit hardest", async () => {
    setup({ entry: "/?view=hurt" });
    expect(
      await screen.findByRole("button", { name: "View: Who is hit hardest" }),
    ).toBeVisible();
    expect(
      await screen.findByRole("button", { name: /^Split by/ }),
    ).toBeVisible();
  });

  // The design's full-width views hide the controls they ignore: Measure
  // on Trends, Spend, Fix first, Silent and Evals, Compare everywhere but
  // What moved, Split by everywhere but Who is hit hardest.
  it.each([
    ["trends", "New, growing or fading"],
    ["spend", "Where the money goes"],
    ["fixfirst", "What to fix first"],
    ["silent", "Struggles with few errors"],
    ["evals", "Evals vs users"],
  ])("hides Measure, Split by and Compare on %s", async (id, title) => {
    setup({ entry: `/?view=${id}` });
    expect(
      await screen.findByRole("button", { name: `View: ${title}` }),
    ).toBeVisible();
    await waitFor(() => expect(readsOf("measures")).toBeGreaterThan(0));
    await settle();
    expect(screen.queryByRole("button", { name: /^Measure: / })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Compare: / })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Split by/ })).toBeNull();
  });

  it("keeps Measure but not Compare on Who is hit hardest", async () => {
    setup({ entry: "/?view=hurt" });
    expect(
      await screen.findByRole(
        "button",
        { name: /^Measure: / },
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Compare: / })).toBeNull();
  });

  it("keeps Measure and Compare but not Split by on What moved", async () => {
    setup({ entry: "/?view=moved" });
    expect(
      await screen.findByRole(
        "button",
        { name: /^Measure: / },
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Compare: Previous 7 days" }),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Split by/ })).toBeNull();
  });

  // QA: on View › Map six Explore tiles were bare icons, while the hub draws
  // them from the project's data (overview.js renderExploreTiles).
  it("draws the Explore tiles from the data on View › Map", async () => {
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
      await screen.findByTestId("tile-chart-trends", undefined, {
        timeout: 8000,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("tile-icon-trends")).toBeNull();
  });

  it("gives the map's card the page's filters", async () => {
    // The card reads once it is near the screen: it is, as soon as watched.
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback) {
          this.observe = () => callback([{ isIntersecting: true }]);
          this.disconnect = () => {};
        }
      },
    );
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
    setup({
      entry: `/?cohort=${cohort}`,
      liveCohorts,
      config: {
        lenses: [
          { id: "want", name: "What users want" },
          { id: "did", name: "What the AI did", map_only: true },
        ],
      },
    });
    // The Map tile reads the map without them; the card reads it with them.
    await waitFor(
      () => {
        const maps = state.get.mock.calls.filter(([url]) =>
          url.endsWith("/map/"),
        );
        const sent = maps.map(([, options]) =>
          String(options?.params?.filters),
        );
        expect(sent.some((filters) => filters.includes("duration"))).toBe(true);
      },
      { timeout: 8000 },
    );
    vi.unstubAllGlobals();
  });

  // Open full view on a card that draws What the AI did opened the map of
  // What users want.
  it.each([
    ["What the AI did", "Group by: What the AI did"],
    ["Where AI falls short", "Group by: Where AI falls short"],
  ])("opens the full map on %s, as drawn", async (picked, shown) => {
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback) {
          this.observe = () => callback([{ isIntersecting: true }]);
          this.disconnect = () => {};
        }
      },
    );
    serve({
      map: () =>
        ok({
          layout_version: "v1",
          meta: {
            state: "ok",
            days: Array.from(
              { length: 14 },
              (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
            ),
            sessions_per_point: 1,
            total: 8,
            unit_label: { one: "session", many: "sessions" },
            answer: { text: "Refunds · 8 sessions", bad: null },
            highlights: [],
          },
          clusters: [
            {
              id: "refunds",
              topic_id: "refunds",
              name: "Refunds",
              kind: "topic",
              color_index: 1,
              size: 8,
              prev_size: 8,
              outcome_mix: {
                resolved: 8,
                partial: 0,
                escalated: 0,
                unresolved: 0,
              },
              flags: {},
              lobes: [],
            },
          ],
          points: Array.from({ length: 8 }, (_, i) => ({
            id: `p${i}`,
            cluster_id: "refunds",
            x: (i % 4) * 0.2,
            y: (i % 3) * 0.2,
            z: 0,
            day: 12,
            outcome: "resolved",
            summary: `Refund ${i}`,
            sessions: 1,
          })),
        }),
    });
    setup({
      config: {
        lenses: [
          { id: "want", name: "What users want" },
          { id: "short", name: "Where AI falls short" },
          { id: "did", name: "What the AI did", map_only: true },
        ],
      },
    });
    fireEvent.click(
      await screen.findByRole(
        "button",
        { name: "Map of: What users want" },
        { timeout: 8000 },
      ),
    );
    fireEvent.click(
      within(screen.getByRole("menu", { name: "Map of" })).getByRole(
        "menuitem",
        { name: new RegExp(`^${picked}`) },
      ),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Open full view" }),
    );
    expect(
      await screen.findByRole("button", { name: "View: Map" }),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: shown })).toBeVisible();
    vi.unstubAllGlobals();
  });

  it("leaves Split by off the map's toolbar", async () => {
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
      await screen.findByRole("button", { name: "View: Map" }),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Split by/ })).toBeNull();
  });
});

// The first run on real sessions put two thirds of them in no topic; the list,
// its export and its empty state counted none of them.
describe("the sessions in none of the topics", () => {
  const OTHER = {
    sessions: 649,
    label: "Other",
    share: 0.56,
    users: 40,
    outcomes: {
      resolved: 400,
      partial: 0,
      escalated: 0,
      unresolved: 249,
      unclear: 0,
    },
    feelings: null,
    measure: { value: 0.62, previous: null, delta: null, significant: false },
    cost: null,
  };
  const withOther = (topics) => ({
    ...overviewOf(topics, { sessions: 1157, matched_sessions: 1157 }),
    other: OTHER,
  });

  it("end the list, and the search for a topic leaves them out", async () => {
    serve({ overview: () => ok(withOther([REFUNDS])) });
    setup();
    await table();
    expect(screen.getByTestId("other-row")).toHaveTextContent("Other · 56%");
    expect(screen.getByTestId("other-row")).toHaveTextContent("649");
    const find = { name: "Find a topic by name" };
    fireEvent.click(screen.getByRole("button", find));
    fireEvent.change(screen.getByRole("textbox", find), {
      target: { value: "refund" },
    });
    await waitFor(() => expect(screen.queryByTestId("other-row")).toBeNull());
    await table();
  });

  it("are never no sessions, when no topic has any", async () => {
    const empty = { ...REFUNDS, sessions: 0, outcomes: null };
    serve({ overview: () => ok(withOther([empty])) });
    setup();
    await table();
    expect(screen.getByTestId("other-row")).toBeVisible();
    expect(screen.queryByText("No sessions in this period")).toBeNull();
    expect(
      screen.getByText("None of the topics has sessions in this period"),
    ).toBeVisible();
  });
});

// How users feel was drawn as an ordinary grouping (four feelings, by
// resolution rate); the design draws the requests split by feeling.
describe("How users feel, by request", () => {
  // A feeling's topic: all its sessions end in that feeling.
  const feelTopic = (id, name, sessions) => ({
    ...REFUNDS,
    id,
    lens: "feel",
    name,
    sessions,
    feelings: {
      satisfied: 0,
      neutral: 0,
      confused: 0,
      frustrated: 0,
      [name.toLowerCase()]: sessions,
    },
  });
  const wantTopic = (id, name, value, feelings) => ({
    ...REFUNDS,
    id,
    lens: "want",
    name,
    sessions: 500,
    feelings,
    measure: { value, previous: null, delta: null, significant: false },
  });
  const FEELINGS = {
    satisfied: 600,
    neutral: 250,
    confused: 50,
    frustrated: 100,
  };
  const answerFeel = (other = null) =>
    state.get.mockImplementation((url, config) => {
      reads.push(url);
      const kind = url.split("/").filter(Boolean).pop();
      if (kind === "overview" && config?.params?.lens === "want")
        return ok({
          other,
          ...overviewOf(
            [
              wantTopic("refunds", "Refunds", 0.3, {
                satisfied: 200,
                neutral: 100,
                confused: 50,
                frustrated: 150,
              }),
              wantTopic("track", "Track an order", 0.1, {
                satisfied: 400,
                neutral: 50,
                confused: 0,
                frustrated: 50,
              }),
            ],
            {
              sessions: 1000,
              matched_sessions: 1000,
              measure: { value: 0.2 },
            },
          ),
        });
      if (kind === "overview")
        return ok({
          ...overviewOf([
            feelTopic("sat", "Satisfied", 600),
            feelTopic("neu", "Neutral", 250),
            feelTopic("con", "Confused", 50),
            feelTopic("fru", "Frustrated", 100),
            feelTopic("ign", "Agent ignores feedback", 19),
          ]),
          feelings: FEELINGS,
        });
      return answers[kind] ? answers[kind]() : fail();
    });
  const feelConfig = {
    lenses: [
      { id: "want", name: "What users want" },
      { id: "feel", name: "How users feel" },
    ],
  };

  // QA: the feel Table's key led with the outcome colours and Ended badly.
  // Its bars are drawn by feeling, and its key says only what those mean.
  it("fills the feel Table by feeling and defines only the feelings", async () => {
    answerFeel();
    setup({ entry: "/?lens=feel&view=table", config: feelConfig });
    const frustrated = await screen.findByRole(
      "img",
      { name: "Frustrated 100%" },
      { timeout: 8000 },
    );
    expect(frustrated).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "What the colours mean" }),
    );
    const meaning = await screen.findByTestId("feel-legend-meaning");
    expect(meaning).toHaveTextContent(
      "Satisfied: gave thanks or praise, or said it worked.",
    );
    expect(meaning).toHaveTextContent(
      "Neutral: nothing they wrote shows a feeling.",
    );
    expect(screen.queryByTestId("ended-badly-meaning")).toBeNull();
  });

  // The first real run: 778 of 807 users showed no feeling, and the table
  // called them Other.
  it("gives who showed no feeling a row of their own in the Table", async () => {
    const felt = {
      satisfied: 1,
      neutral: 0,
      confused: 0,
      frustrated: 2,
    };
    const none = {
      ...overviewOf([feelTopic("angry", "Frustrated", 26)], {
        sessions: 807,
        matched_sessions: 807,
      }),
      other: {
        ...{ sessions: 3, label: "Other", share: 0.004, feelings: felt },
        ...{ users: null, outcomes: null, measure: null, cost: null },
      },
      no_feeling: { sessions: 778, share: 0.964 },
      feelings: { satisfied: 1, neutral: 778, confused: 0, frustrated: 28 },
    };
    serve({ overview: () => ok(none) });
    setup({ entry: "/?lens=feel&view=table", config: feelConfig });
    const row = await screen.findByTestId("no-feeling-table-row", undefined, {
      timeout: 8000,
    });
    const texts = (from) =>
      within(from)
        .getAllByRole("cell")
        .map((cell) => cell.textContent)
        .slice(0, 3);
    expect(texts(row)).toEqual(["Showed no feeling", "778", "96%"]);
    const other = screen.getByTestId("other-table-row");
    expect(texts(other).slice(0, 2)).toEqual(["Other", "3"]);
    fireEvent.mouseOver(within(other).getByText("Other"));
    expect(
      await screen.findByText(
        "In these sessions the user showed a feeling that fits none of the topics",
      ),
    ).toBeInTheDocument();
    cleanup();
    // Nobody showed one: the sessions are there, and the page says so.
    const topic = { ...feelTopic("angry", "Frustrated", 0), outcomes: null };
    serve({
      overview: () =>
        ok({ ...none, topics: [topic], other: { ...none.other, sessions: 0 } }),
    });
    setup({ entry: "/?lens=feel&view=table", config: feelConfig });
    expect(
      await screen.findByTestId("no-feeling-table-row", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    expect(screen.queryByTestId("other-table-row")).toBeNull();
    expect(screen.queryByText("No sessions in this period")).toBeNull();
  });

  it("draws every session by feeling, then each request split by feeling with its share", async () => {
    answerFeel();
    setup({ entry: "/?lens=feel", config: feelConfig });
    const picture = await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    expect(within(picture).getByText("All 1,000 sessions")).toBeVisible();
    const refunds = await within(picture).findByRole("link", {
      name: "Refunds: 30% frustrated",
    });
    // 10 points above the 20% average.
    expect(within(refunds).getByTestId("feel-call-out")).toHaveTextContent(
      "+10 vs avg",
    );
    const track = within(picture).getByRole("link", {
      name: "Track an order: 10% frustrated",
    });
    expect(within(track).queryByTestId("feel-call-out")).toBeNull();
    // A topic of feeling that no part of the bar opens has a way in.
    const own = within(within(picture).getByTestId("feel-topics"));
    expect(own.getAllByRole("link")).toHaveLength(1);
    expect(
      own.getByRole("link", { name: "Agent ignores feedback (19)" }),
    ).toHaveAttribute("href", expect.stringContaining("/topics/feel/ign"));
    expect(
      screen.getByRole("button", { name: "Measure: Frustrated share" }),
    ).toBeVisible();
    // The requests are read with the feeling's share, highest first.
    expect(
      state.get.mock.calls.some(
        ([url, config]) =>
          url.endsWith("/overview/") &&
          config?.params?.lens === "want" &&
          config.params.measure === "frustrated_share" &&
          config.params.sort === "measure",
      ),
    ).toBe(true);
  });

  // The rows read 7%, 0%, 0% under a 12% total: nearly every frustrated
  // session was in no request, and no row said so.
  it("ends with the sessions in none of the requests, never called out", async () => {
    answerFeel({
      sessions: 400,
      label: "Other",
      share: 0.29,
      feelings: { satisfied: 100, neutral: 60, confused: 0, frustrated: 240 },
      measure: { value: 0.6, previous: null, delta: null, significant: false },
    });
    setup({ entry: "/?lens=feel", config: feelConfig });
    const picture = await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    const last = await within(picture).findByTestId("feel-other");
    expect(last).toHaveTextContent(/^Other400/);
    expect(last).toHaveTextContent("60%");
    expect(
      within(last).getByRole("img", {
        name: "Satisfied 25%, Neutral 15%, Confused 0%, Frustrated 60%",
      }),
    ).toBeInTheDocument();
    expect(within(last).queryByTestId("feel-call-out")).toBeNull();
    expect(last).not.toHaveAttribute("href");
  });

  // 506 sessions at the top, 1k in the status and 150 beside a share of 72:
  // three totals on one page, none of them explained.
  it("says how many sessions the shares are of, where not all have a feeling", async () => {
    const quiet = wantTopic("quiet", "Say hello", 0.07, {
      satisfied: 20,
      neutral: 40,
      confused: 7,
      frustrated: 5,
    });
    state.get.mockImplementation((url, config) => {
      const kind = url.split("/").filter(Boolean).pop();
      const whole = {
        sessions: 1024,
        matched_sessions: 1024,
        measure: { value: 0.12 },
      };
      if (kind === "overview" && config?.params?.lens === "want")
        return ok(overviewOf([{ ...quiet, sessions: 150 }], whole));
      if (kind === "overview")
        return ok({
          ...overviewOf([feelTopic("neu", "Neutral", 506)], whole),
          feelings: {
            satisfied: 87,
            neutral: 323,
            confused: 37,
            frustrated: 59,
          },
        });
      return answers[kind] ? answers[kind]() : fail();
    });
    setup({ entry: "/?lens=feel", config: feelConfig });
    const picture = await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    expect(
      within(picture).getByText("506 of 1,024 sessions with a feeling"),
    ).toHaveAttribute(
      "title",
      "In the other 518 the user gave no sign of how they felt, so no share counts them.",
    );
    const row = await within(picture).findByRole("link", {
      name: "Say hello: 7% frustrated",
    });
    expect(within(row).getByTestId("feel-count")).toHaveTextContent(
      /^72 of 150$/,
    );
  });

  it("reads the other built-in groupings ahead once this one has landed", async () => {
    answerFeel();
    setup({ entry: "/?lens=feel", config: feelConfig });
    await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    // What users want's own list and cards, with its default measure, so
    // switching Group by finds them read.
    await waitFor(() =>
      expect(
        state.get.mock.calls.some(
          ([url, config]) =>
            url.endsWith("/changes/") && config?.params?.lens === "want",
        ),
      ).toBe(true),
    );
    expect(
      state.get.mock.calls.some(
        ([url, config]) =>
          url.endsWith("/overview/") &&
          config?.params?.lens === "want" &&
          config.params.measure === "resolution_rate",
      ),
    ).toBe(true);
    // A refetch of this grouping reads nothing ahead again.
    const wantCards = () =>
      state.get.mock.calls.filter(
        ([url, config]) =>
          url.endsWith("/changes/") && config?.params?.lens === "want",
      ).length;
    expect(wantCards()).toBe(1);
    refresh();
    await waitFor(() => expect(readsOf("changes")).toBeGreaterThan(2));
    await settle();
    expect(wantCards()).toBe(1);
  });

  // QA: the picture's Sort offered outcome sorts that did nothing, and its
  // legend could not be clicked, so the feelings were never defined there.
  it("sorts only by the share, size or name, and defines the feelings from its legend", async () => {
    answerFeel();
    setup({ entry: "/?lens=feel", config: feelConfig });
    const picture = await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Sort: Highest frustrated share" }),
    );
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      expect.stringMatching(/^Highest frustrated share/),
      expect.stringMatching(/^Most sessions/),
      "Name A–Z",
    ]);
    fireEvent.keyDown(screen.getAllByRole("menuitem")[0], { key: "Escape" });
    fireEvent.click(
      within(picture).getByRole("button", { name: "What the colours mean" }),
    );
    // A feeling is read from the user's own words, and said so.
    const meaning = await screen.findByTestId("feel-legend-meaning");
    expect(meaning).toHaveTextContent(
      "Topics reads what the user wrote and picks one feeling from their own words alone.",
    );
    expect(meaning).toHaveTextContent(
      "Frustrated: complained, said it is wrong, or asked again in annoyance.",
    );
    expect(meaning).not.toHaveTextContent("Ended badly");
    expect(meaning).not.toHaveTextContent("Resolved");
  });

  it("re-reads the requests by the share picked in Measure", async () => {
    answerFeel();
    setup({
      entry: "/?lens=feel&measure=satisfied_share",
      config: feelConfig,
    });
    await screen.findByRole(
      "region",
      { name: "How users feel, by request" },
      { timeout: 8000 },
    );
    expect(
      screen.getByRole("button", { name: "Measure: Satisfied share" }),
    ).toBeVisible();
    await waitFor(() =>
      expect(
        state.get.mock.calls.some(
          ([url, config]) =>
            url.endsWith("/overview/") &&
            config?.params?.lens === "want" &&
            config.params.measure === "satisfied_share",
        ),
      ).toBe(true),
    );
    // The feelings' own read keeps the page's measure.
    expect(
      state.get.mock.calls.some(
        ([url, config]) =>
          url.endsWith("/overview/") &&
          config?.params?.lens === "feel" &&
          config.params.measure === "satisfied_share",
      ),
    ).toBe(false);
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

  it("says no sessions match when the filters leave no topic row", async () => {
    const liveCohorts = createLiveCohorts("one", "ws");
    const cohort = liveCohorts.save([
      {
        field: "duration",
        fieldType: "number",
        apiColType: "SYSTEM_METRIC",
        operator: "greater_than",
        value: "99999999",
      },
    ]);
    serve({
      overview: () =>
        ok(overviewOf([], { sessions: 184230, matched_sessions: 0 })),
    });
    setup({ entry: `/?cohort=${cohort}`, liveCohorts });
    const title = await screen.findByText("No matching sessions", undefined, {
      timeout: 8000,
    });
    const empty = within(title.closest('[role="status"]'));
    expect(empty.getByRole("button", { name: "Edit filters" })).toBeVisible();
    expect(empty.getByRole("button", { name: "Clear filters" })).toBeVisible();
    expect(screen.queryByText("No topics in this period")).toBeNull();
  });
});

describe("the first sort", () => {
  it("says once when the first sort finishes", () => {
    enqueueSnackbar.mockClear();
    const client = newClient();
    const sorting = { status: "backfilling", backfill: { done: 8, total: 50 } };
    const view = setup({ client, config: sorting });
    const finished = () =>
      enqueueSnackbar.mock.calls.filter(([message]) =>
        String(message).startsWith("Sorting finished"),
      );
    expect(finished()).toHaveLength(0);
    view.rerender(page({ client, config: {} }));
    // No count of its own: the status beside it says how many.
    expect(finished()).toEqual([
      [
        "Sorting finished. Topics now count the last 30 days.",
        { variant: "success" },
      ],
    ]);
    // A later config read, still live, says nothing more.
    view.rerender(page({ client, config: { coverage_rate: 0.9 } }));
    expect(finished()).toHaveLength(1);
  });

  it("says when the first sort stopped at the most it reads", () => {
    enqueueSnackbar.mockClear();
    const client = newClient();
    const backfill = { done: 19950, total: 20000, capped: true };
    const view = setup({ client, config: { status: "backfilling", backfill } });
    view.rerender(page({ client, config: {} }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Sorting finished with 20,000 sessions, the most a first sort reads. Topics count part of the last 30 days, this week first.",
      { variant: "success" },
    );
  });

  const sortingOf = (done, patch = {}) => ({
    status: "backfilling",
    backfill: { done, total: 3440 },
    topics_per_lens: { want: 5 },
    ...patch,
  });

  it("shows the topics found and what they hold so far, by the batch", async () => {
    let held = 40;
    serve({
      overview: () =>
        ok(
          overviewOf(
            [{ ...REFUNDS, sessions: held, measure: { value: 0.61 } }],
            { sessions: held, matched_sessions: held },
          ),
        ),
    });
    const client = newClient();
    const view = setup({ client, config: sortingOf(340) });
    const count = async (text) =>
      expect(await screen.findByTestId("topic-row-count")).toHaveTextContent(
        text,
      );
    await count("40");
    expect(screen.getByText("What users want · 1 topic")).toBeVisible();
    expect(screen.getByTestId("backfill-progress")).toHaveTextContent(
      "Sorting the last 30 days · 9% · 340 of 3,440 sessions",
    );
    expect(screen.queryByText("Finding your first topics")).toBeNull();
    // Counts so far, compared with nothing: the days before are sorted last.
    expect(
      state.get.mock.calls.find(([url]) => url.endsWith("/overview/"))[1].params
        .compare,
    ).toBe("none");
    expect(readsOf("changes")).toBe(0);
    expect(screen.queryByText("Worth your attention")).toBeNull();
    // The settings read reports the next batch: the list is read again.
    held = 85;
    view.rerender(page({ client, config: sortingOf(390) }));
    await waitFor(() =>
      expect(screen.getByTestId("topic-row-count")).toHaveTextContent("85"),
    );
    // A topic page waits for the sort, and says so.
    enqueueSnackbar.mockClear();
    fireEvent.click(screen.getByTestId("topic-row-name"));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Topic pages open when the first sort is done.",
      { variant: "info" },
    );
  });

  it("shows no share of a sort that has not found its first topics", () => {
    setup({ config: sortingOf(0, { topics_per_lens: {} }) });
    expect(screen.getByText("Finding your first topics")).toBeVisible();
    expect(screen.getByTestId("topics-status")).toHaveTextContent(
      /^Finding topics$/,
    );
    expect(screen.getByTestId("backfill-progress")).toHaveTextContent(
      "Reading a sample of your sessions for topics first. This can take several minutes.",
    );
    expect(
      screen.getByRole("progressbar", { name: "Sorting progress" }),
    ).not.toHaveAttribute("aria-valuenow");
    expect(readsOf("overview")).toBe(0);
  });

  it("says when the sample held no topics of a grouping", () => {
    setup({ config: sortingOf(340, { topics_per_lens: { short: 3 } }) });
    expect(screen.getByText("Finding your first topics")).toBeVisible();
    cleanup();
    setup({
      config: sortingOf(340, {
        lenses: [
          { id: "want", name: "What users want" },
          { id: "short", name: "Where AI falls short" },
        ],
        topics_per_lens: { short: 3 },
      }),
    });
    expect(screen.getByText("No topics in What users want yet")).toBeVisible();
    expect(readsOf("overview")).toBe(0);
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
    // Back two hours later: a newer window, which takes a while to read.
    ahead(2 * 3600000);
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

  it("asks every read for a window that ends on the next whole hour", async () => {
    // Hours after any window an earlier test read, so none is kept.
    ahead(5 * 3600000);
    setup();
    await waitFor(() => expect(readsOf("overview")).toBeGreaterThan(0));
    await waitFor(() => expect(readsOf("changes")).toBeGreaterThan(0));
    const sent = (kind) =>
      state.get.mock.calls.findLast(([url]) => url.endsWith(`/${kind}/`))[1]
        .params;
    for (const kind of ["overview", "changes"]) {
      const { start, end } = sent(kind);
      const at = Date.parse(end);
      expect(at % 3600000).toBe(0);
      expect(at - Date.now()).toBeGreaterThanOrEqual(0);
      expect(at - Date.now()).toBeLessThanOrEqual(3600000);
      expect(at - Date.parse(start)).toBe(7 * 86400000);
    }
  });

  // ?start=2026-12-16&end=2026-12-19 read and showed Past 7D.
  it("reads the dates its address names, and shows them as the range", async () => {
    setup({ entry: "/?start=2026-12-16&end=2026-12-19" });
    await table();
    // It ends as Dec 19 begins.
    const range = screen.getByRole("button", {
      name: "Time range: Dec 16 – Dec 18",
    });
    for (const kind of ["overview", "changes"])
      expect(
        state.get.mock.calls.findLast(([url]) => url.endsWith(`/${kind}/`))[1]
          .params,
      ).toMatchObject({
        start: "2026-12-16T00:00:00.000Z",
        end: "2026-12-19T00:00:00.000Z",
      });
    // A preset takes their place.
    fireEvent.click(range);
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 30D" }));
    expect(
      await screen.findByRole("button", { name: "Time range: Past 30D" }),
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
