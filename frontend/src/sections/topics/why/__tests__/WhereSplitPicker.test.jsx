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
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  query: null,
  catalog: null,
  catalogReads: [],
}));

vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// The property catalog is read through its own hook, tested with it; here
// it answers with the attributes each test sets.
vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  usePropertyCatalog: (options) => {
    state.catalogReads.push(options);
    return state.catalog;
  },
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: () => state.query,
}));

import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  countWords,
  splitErrorText,
  splitOptions,
  splitRequest,
  whereModel,
} from "../whyApi";
import SplitPicker from "../SplitPicker";
import WhyPage from "../WhyPage";
import {
  MODEL_EVENT,
  breakdownExplanation,
  costOverlapExplanation,
  explanation,
  planSplitResult,
  serviceSplit,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";
const DECOMPOSE = "/tracer/why/decompose/";
const METRIC_ID = "7d9f3c1e-0000-4000-8000-000000000001";
// The windows the saved split compares: the same length either side of the
// onset, Nov 24, 22:00, the before one starting no earlier than the window.
const BEFORE = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-11-24T22:00:00.000Z",
};
const AFTER = {
  start: "2026-11-24T22:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const PLAN_ANSWER = "free −42 · overall −31";
const SAVED_ANSWER = "checkout −37 · overall −31";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

// A span attribute as the property catalog lists it, with the types seen.
const attribute = (name, types = ["string"]) => ({
  name,
  property_id: `custom_attribute:${name}`,
  ...(types ? { attribute_types: types } : {}),
});

const catalogOf = (overrides = {}) => ({
  metrics: [
    attribute("plan"),
    {
      name: "gen_ai.prompt.template.version",
      property_id: "custom_attribute:gen_ai.prompt.template.version",
      attribute_types: ["string"],
    },
  ],
  isLoading: false,
  isError: false,
  isFetching: false,
  isFetchingNextPage: false,
  hasNextPage: false,
  fetchNextPage: vi.fn(),
  refetch: vi.fn(),
  ...overrides,
});

const answered = (result) => ({ data: { status: true, result } });

// A split row as the decompose read writes it.
const row = (key, r0, r1, extra = {}) => ({
  key,
  kind: "value",
  n0: 400,
  n1: 420,
  r0,
  r1,
  change: r1 - r0,
  range: 4.1,
  worst: false,
  ...extra,
});

// A split by plan that rose overall, the free plan the most.
const risingSplit = (split = {}) =>
  planSplitResult({
    delta: 12.4,
    delta_display: 12,
    segments: [row("free", 50, 62, { worst: true }), row("plus", 60, 64)],
    ...split,
  });

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

// The section is named by its title, which follows the split it shows.
const where = () => screen.getByTestId("why-where");
const picker = () =>
  within(where()).getByRole("button", { name: /^Split by: / });
const answer = () => within(where()).getByTestId("why-where-answer");
const rowTexts = () =>
  within(where())
    .queryAllByTestId("why-where-row")
    .map((row) => row.textContent);
const openMenu = () => {
  fireEvent.click(picker());
  return screen.getByRole("menu");
};
const pick = (name) => {
  const menu = openMenu();
  fireEvent.click(within(menu).getByRole("menuitem", { name }));
};

let post;

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  state.query = loaded(breakdownExplanation());
  state.catalog = catalogOf();
  state.catalogReads = [];
  vi.mocked(enqueueSnackbar).mockClear();
  post = vi.spyOn(axios, "post");
  post.mockResolvedValue(answered(planSplitResult()));
});

afterEach(() => {
  post.mockRestore();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("Split by", () => {
  it("reads Split by: Auto at rest and reads nothing until it opens", () => {
    renderPage();
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(picker()).toHaveAttribute("aria-haspopup", "menu");
    expect(state.catalogReads).toHaveLength(0);
    expect(post).not.toHaveBeenCalled();
  });

  it("lists Auto, which names the service it draws, and the project's attributes", () => {
    renderPage();
    const menu = openMenu();
    expect(menu).toHaveAccessibleName("Split by: Auto");
    const items = within(menu).getAllByRole("menuitem");
    // The split Auto draws is listed once, as Auto, not again as "service".
    expect(items.map((item) => item.textContent)).toEqual([
      "Autoservice",
      "plan",
      "gen_ai.prompt.template.version",
    ]);
    expect(items[0]).toHaveClass("Mui-selected");
    expect(state.catalogReads[0]).toMatchObject({
      category: "custom_attribute",
      source: "traces",
      projectIds: ["p1"],
    });
  });

  it("offers only attributes seen as text, which the split can read", () => {
    state.catalog = catalogOf({
      metrics: [
        attribute("plan"),
        attribute("is_retry", ["boolean"]),
        attribute("tokens", ["number"]),
        attribute("tier", ["number", "string"]),
        attribute("region", null),
      ],
    });
    renderPage();
    const items = within(openMenu()).getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Autoservice",
      "plan",
    ]);
  });

  it.each([
    ["service", 'Attribute "service"'],
    // Spaces are a name too, shown so they can be seen.
    ["  ", 'Attribute "␣␣"'],
  ])(
    "names a custom %j apart from the service, and sends its key as written",
    async (name, label) => {
      state.catalog = catalogOf({ metrics: [attribute(name)] });
      renderPage();
      pick(label);
      await screen.findByText(PLAN_ANSWER);
      expect(post.mock.calls[0][1].segment_key).toBe(`attr:${name}`);
      expect(picker()).toHaveAccessibleName(`Split by: ${label}`);
      // The built-in service is still its own item: Auto, which draws it.
      const menu = openMenu();
      expect(
        within(menu).getByRole("menuitem", { name: /^Auto/ }),
      ).toHaveTextContent(/^Autoservice$/);
      expect(
        within(menu).queryByRole("menuitem", { name: "service" }),
      ).toBeNull();
    },
  );

  it("reads the split for a picked key once, and redraws the rows", async () => {
    renderPage();
    pick("plan");
    expect(screen.queryByRole("menu")).toBeNull();
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(
      DECOMPOSE,
      {
        project_id: "p1",
        metric: { type: "eval_metric", id: METRIC_ID },
        before: BEFORE,
        after: AFTER,
        segment_key: "attr:plan",
        candidate: { kind: "prompt" },
      },
      expect.objectContaining({ signal: expect.anything() }),
    );
    expect(rowTexts()).toEqual(["free−42", "plus−27", "pro−24", "Other−22"]);
    const rows = within(where()).getAllByTestId("why-where-row");
    expect(rows.map((row) => row.dataset.worst ?? null)).toEqual([
      "true",
      null,
      null,
      null,
    ]);
    expect(picker()).toHaveAccessibleName("Split by: plan");
    // The section keeps its title and its name.
    expect(where()).toHaveAttribute("data-testid", "why-where");
  });

  it("splits by the service when the saved split is by another key", async () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          cause_event_id: MODEL_EVENT,
          decompose: {
            ...breakdownExplanation().result.decompose,
            segment_key: "attr:region",
          },
        },
      }),
    );
    renderPage();
    pick("service");
    await screen.findByText(PLAN_ANSWER);
    expect(post.mock.calls[0][1]).toMatchObject({
      segment_key: "service_name",
      candidate: { kind: "model" },
    });
  });

  it("says the chart already draws the change's own attribute, and reads nothing", () => {
    renderPage();
    pick("gen_ai.prompt.template.version");
    expect(enqueueSnackbar).toHaveBeenCalledWith("Already drawn on the chart", {
      variant: "info",
    });
    expect(post).not.toHaveBeenCalled();
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(answer()).toHaveTextContent(SAVED_ANSWER);
  });

  it("does not say the chart draws the change's own attribute when it draws no comparison", () => {
    // The prompt still leads, but the run kept no comparison for it.
    state.query = loaded(breakdownExplanation({ result: { comparisons: {} } }));
    renderPage();
    pick("gen_ai.prompt.template.version");
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Can't split by the change's own attribute",
      { variant: "info" },
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Already drawn on the chart",
      expect.anything(),
    );
    expect(post).not.toHaveBeenCalled();
    expect(rowTexts()).toHaveLength(5);
  });

  it("titles a picked split by its own change, and the saved title comes back on Auto", async () => {
    post.mockResolvedValue(answered(risingSplit()));
    renderPage();
    pick("plan");
    expect(
      await screen.findByRole("region", { name: "Where it rose" }),
    ).toBeInTheDocument();
    expect(answer()).toHaveTextContent("free +12 · overall +12");
    expect(within(where()).getByRole("list")).toHaveAccessibleName(
      "Where it rose",
    );
    pick(/^Auto/);
    expect(
      screen.getByRole("region", { name: "Where it dropped" }),
    ).toBeInTheDocument();
    expect(answer()).toHaveTextContent(SAVED_ANSWER);
  });

  it("colours the worst row by its own change: a rising error rate is worse though the whole rate fell", async () => {
    state.query = loaded(
      breakdownExplanation({
        request: {
          ...explanation().request,
          metric: { type: "system_metric", id: "error_rate" },
        },
      }),
    );
    // The whole rate fell 16 points; the worst row rose 12.
    post.mockResolvedValue(
      answered(risingSplit({ delta: -16.4, delta_display: -16 })),
    );
    renderPage();
    pick("plan");
    await screen.findByText("free +12 · overall −16");
    const worst = within(where())
      .getAllByTestId("why-where-row")
      .find((row) => row.dataset.worst === "true");
    expect(within(worst).getByText("+12")).toHaveStyle({
      color: theme.palette.status.danger.solid,
    });
  });

  it("goes back to the saved split on Auto, without a read", async () => {
    renderPage();
    pick("plan");
    await screen.findByText(PLAN_ANSWER);
    pick(/^Auto/);
    expect(answer()).toHaveTextContent(SAVED_ANSWER);
    expect(rowTexts()).toEqual([
      "checkout−37",
      "refunds−28",
      "orders−27",
      "Not set−20",
      "Other−22",
    ]);
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("says a picked split was read live, and when, also when read again from the cache", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(new Date("2026-12-03T09:15:00Z"));
      renderPage();
      // The saved figures keep their own time.
      expect(screen.getByTestId("why-scope-snapshot")).toHaveTextContent(
        "Numbers as of Dec 2, 00:00 UTC",
      );
      pick("plan");
      await screen.findByText(PLAN_ANSWER);
      const live = "Read live Dec 3, 09:15 UTC";
      expect(within(where()).getByTestId("why-where-live")).toHaveTextContent(
        live,
      );
      pick(/^Auto/);
      expect(within(where()).queryByTestId("why-where-live")).toBeNull();
      // Picked again later: the same read, so the same time, and no new read.
      vi.setSystemTime(new Date("2026-12-03T11:40:00Z"));
      pick("plan");
      expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
      expect(within(where()).getByTestId("why-where-live")).toHaveTextContent(
        live,
      );
      expect(post).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("says the saved split is already drawn when Auto is picked again, with no read", () => {
    renderPage();
    pick(/^Auto/);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Already split by service", {
      variant: "info",
    });
    expect(post).not.toHaveBeenCalled();
    expect(picker()).toHaveAccessibleName("Split by: Auto");
    expect(answer()).toHaveTextContent(SAVED_ANSWER);
  });

  it("says a picked split is already drawn when it is picked again", async () => {
    renderPage();
    pick("plan");
    await screen.findByText(PLAN_ANSWER);
    pick("plan");
    expect(enqueueSnackbar).toHaveBeenCalledWith("Already split by plan", {
      variant: "info",
    });
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("reads the saved key again from Auto when its saved split could not be read", async () => {
    state.query = loaded(
      breakdownExplanation({
        result: {
          decompose: serviceSplit({ segments: [] }, { reason: "unavailable" }),
        },
      }),
    );
    renderPage();
    expect(answer()).toHaveTextContent("Could not be read for this window");
    // The service is listed once, as Auto, which reads it again.
    const items = within(openMenu()).getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Autoservice",
      "plan",
      "gen_ai.prompt.template.version",
    ]);
    fireEvent.click(items[0]);
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
    expect(post.mock.calls[0][1]).toMatchObject({
      segment_key: "service_name",
    });
    expect(picker()).toHaveAccessibleName("Split by: service");
  });

  it("lists the service once and says why Auto redraws nothing when it had no values", () => {
    // A whole-project run whose split by service had no values: the menu
    // listed "Auto · service" and "service", and picking either did nothing.
    state.query = loaded(
      breakdownExplanation({
        result: {
          decompose: serviceSplit({ segments: [] }, { reason: "no_segments" }),
        },
      }),
    );
    renderPage();
    expect(answer()).toHaveTextContent(
      "No values to split by in these windows",
    );
    const menu = openMenu();
    expect(
      within(menu).queryByRole("menuitem", { name: "service" }),
    ).toBeNull();
    fireEvent.click(within(menu).getByRole("menuitem", { name: /^Auto/ }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "No values to split by in these windows",
      { variant: "info" },
    );
    expect(post).not.toHaveBeenCalled();
    // Another key still reads.
    pick("plan");
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("shows rows loading while the picked split is read", async () => {
    let finish;
    post.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderPage();
    pick("plan");
    expect(
      within(where()).getByRole("progressbar", {
        name: "Loading the split by plan",
      }),
    ).toBeInTheDocument();
    expect(rowTexts()).toEqual([]);
    expect(within(where()).queryByTestId("why-where-answer")).toBeNull();
    await act(async () => finish(answered(planSplitResult())));
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(within(where()).queryByRole("progressbar")).toBeNull();
  });

  it("says what failed and retries a read the server could not serve", async () => {
    post.mockRejectedValueOnce({ response: { status: 503 } });
    renderPage();
    pick("plan");
    expect(await screen.findByText("Could not be read for this window")).toBe(
      answer(),
    );
    expect(rowTexts()).toEqual([]);
    fireEvent.click(within(where()).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(PLAN_ANSWER)).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(2);
  });

  it("offers no retry for a split the server refuses", async () => {
    post.mockRejectedValueOnce({
      response: { status: 400, data: { result: "raw server text" } },
    });
    renderPage();
    pick("plan");
    expect(await screen.findByText("Can't split by this key")).toBe(answer());
    expect(within(where()).queryByRole("button", { name: "Retry" })).toBeNull();
    // The server's own words are not shown.
    expect(where()).not.toHaveTextContent("raw server text");
  });

  it("says there is not enough to compare when a window had nothing to read", async () => {
    // The read answers with no rows when either side counted nothing.
    post.mockResolvedValue(answered(planSplitResult({ segments: [] })));
    renderPage();
    pick("plan");
    expect(
      await screen.findByText("Not enough data to compare these windows"),
    ).toBe(answer());
    expect(rowTexts()).toEqual([]);
  });

  it("says so when the picked key has no values in the windows", async () => {
    // Every trace in both windows lacks the key: one Not set row.
    const unset = row(null, 90, 70, { kind: "not_set", worst: true });
    post.mockResolvedValue(answered(planSplitResult({ segments: [unset] })));
    renderPage();
    pick("plan");
    expect(await screen.findByText("No values in these windows")).toBe(
      answer(),
    );
    expect(rowTexts()).toEqual([]);
    expect(where()).not.toHaveTextContent("Even across");
  });

  it("keeps a Not set row beside the values it has", async () => {
    const unset = row(null, 90, 70, { kind: "not_set" });
    post.mockResolvedValue(
      answered(
        planSplitResult({
          segments: [row("free", 90, 48, { worst: true }), unset],
        }),
      ),
    );
    renderPage();
    pick("plan");
    await screen.findByText("free −42 · overall −31");
    expect(rowTexts()).toEqual(["free−42", "Not set−20"]);
  });

  it.each([
    [
      "asked inside filters",
      () =>
        breakdownExplanation({
          request: {
            ...explanation().request,
            scope: { filters: [{ key: "service_name", op: "eq", value: "x" }] },
          },
        }),
    ],
    [
      "with no project of its own",
      () => breakdownExplanation({ project_id: null }),
    ],
  ])(
    "keeps the saved split, with no live split, for an explanation %s",
    (_label, saved) => {
      state.query = loaded(saved());
      renderPage();
      expect(within(where()).queryByRole("button")).toBeNull();
      expect(where()).toHaveTextContent("By service");
      expect(answer()).toHaveTextContent(SAVED_ANSWER);
      expect(rowTexts()).toHaveLength(5);
      expect(state.catalogReads).toHaveLength(0);
      expect(post).not.toHaveBeenCalled();
    },
  );

  it("keeps the saved key as a label when no split can be read", () => {
    state.query = loaded(
      breakdownExplanation({
        request: { ...explanation().request, window: {} },
      }),
    );
    renderPage();
    expect(within(where()).queryByRole("button")).toBeNull();
    expect(where()).toHaveTextContent("By service");
    expect(rowTexts()).toHaveLength(5);
  });
});

describe("The picker's list", () => {
  it("says while the attributes load", () => {
    state.catalog = catalogOf({ metrics: [], isLoading: true });
    renderPage();
    const menu = openMenu();
    const loading = within(menu).getByTestId("why-where-split-loading");
    expect(loading).toHaveTextContent("Loading attributes");
    expect(loading).toHaveAttribute("aria-disabled", "true");
    // Auto, which draws the service, can be picked meanwhile.
    expect(within(menu).getAllByRole("menuitem")).toHaveLength(2);
  });

  it("offers a retry when the attributes could not load", () => {
    state.catalog = catalogOf({ metrics: [], isError: true });
    renderPage();
    const menu = openMenu();
    const retry = within(menu).getByRole("menuitem", { name: /Retry/ });
    expect(retry).toHaveTextContent("Could not load attributes");
    fireEvent.click(retry);
    expect(state.catalog.refetch).toHaveBeenCalledTimes(1);
    // Still open: the retry is not a pick.
    expect(screen.getByRole("menu")).toBeInTheDocument();
  });

  it("retries the page that failed after Show more, not the first one", () => {
    state.catalog = catalogOf({
      isError: true,
      isFetchNextPageError: true,
      hasNextPage: true,
    });
    renderPage();
    const menu = openMenu();
    // The names read before stay.
    expect(within(menu).getByRole("menuitem", { name: "plan" })).toBeVisible();
    fireEvent.click(within(menu).getByRole("menuitem", { name: /Retry/ }));
    expect(state.catalog.fetchNextPage).toHaveBeenCalledTimes(1);
    expect(state.catalog.refetch).not.toHaveBeenCalled();
  });

  it("reads the next page of attributes on Show more", () => {
    state.catalog = catalogOf({ hasNextPage: true });
    renderPage();
    const menu = openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Show more" }));
    expect(state.catalog.fetchNextPage).toHaveBeenCalledTimes(1);
  });

  it("keeps Show more in place while the next page loads", () => {
    state.catalog = catalogOf({ hasNextPage: true, isFetchingNextPage: true });
    renderPage();
    const menu = openMenu();
    const more = within(menu).getByRole("menuitem", { name: "Show more" });
    expect(more).toHaveAttribute("aria-disabled", "true");
  });

  it("offers a retry when the attribute pages stop part way", () => {
    state.catalog = catalogOf({ metrics: [], cursorChainStopped: true });
    renderPage();
    const menu = openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: /Retry/ }));
    expect(state.catalog.refetch).toHaveBeenCalledTimes(1);
  });
});

describe("Word caps", () => {
  it("keeps the picker within 3 words", () => {
    renderPage();
    expect(wordsIn(picker())).toBeLessThanOrEqual(3);
  });

  it("keeps the section within 24 words, beside its dots' names, with a picked split", async () => {
    renderPage();
    pick("plan");
    await screen.findByText(PLAN_ANSWER);
    expect(wordsIn(answer())).toBeLessThanOrEqual(10);
    const legend = within(where()).getByTestId("why-where-legend");
    expect(legend).toHaveTextContent(/^BeforeAfter$/);
    expect(wordsIn(where()) - 2).toBeLessThanOrEqual(24);
  });

  it.each([
    ["a fault", { response: { status: 503 } }],
    ["a refusal", { response: { status: 400 } }],
    ["no answer", new Error("Network Error")],
  ])("keeps the answer for %s within 10 words", async (_label, error) => {
    post.mockRejectedValueOnce(error);
    renderPage();
    pick("plan");
    await waitFor(() => expect(answer()).toBeInTheDocument());
    expect(wordsIn(answer())).toBeLessThanOrEqual(10);
  });
});

describe("splitRequest", () => {
  it("reads the saved split's windows, the metric and the leading change", () => {
    expect(splitRequest(breakdownExplanation(), "p1", "attr:plan")).toEqual({
      project_id: "p1",
      metric: { type: "eval_metric", id: METRIC_ID },
      before: BEFORE,
      after: AFTER,
      segment_key: "attr:plan",
      candidate: { kind: "prompt" },
    });
  });

  it("sends no change when none leads", () => {
    const noLead = breakdownExplanation({
      result: { cause_event_id: null, waterfall: [] },
    });
    expect(splitRequest(noLead, "p1", "attr:plan")).not.toHaveProperty(
      "candidate",
    );
  });

  it.each([
    ["no project", breakdownExplanation(), null, "attr:plan"],
    ["no key", breakdownExplanation(), "p1", ""],
    [
      "no onset",
      breakdownExplanation({ result: { change: { is_noise: true } } }),
      "p1",
      "attr:plan",
    ],
    [
      "no window",
      breakdownExplanation({
        request: { ...explanation().request, window: {} },
      }),
      "p1",
      "attr:plan",
    ],
    ["cost, which splits into factors", costOverlapExplanation(), "p1", "x"],
    [
      "a topic's measure, which the split does not read",
      breakdownExplanation({
        request: {
          ...explanation().request,
          metric: {
            type: "topic_measure",
            id: "resolution_rate",
            topic_id: "refund-status",
            lens: "want",
          },
        },
      }),
      "p1",
      "attr:plan",
    ],
  ])("is null with %s", (_label, saved, projectId, key) => {
    expect(splitRequest(saved, projectId, key)).toBeNull();
  });
});

describe("splitOptions and splitErrorText", () => {
  it("lists the service first, then each attribute once", () => {
    expect(
      splitOptions([
        attribute("plan"),
        attribute("plan"),
        attribute(""),
        { name: 3, attribute_types: ["string"] },
        null,
        attribute("region"),
        // Read as text only: other types, more than one, or none named.
        attribute("retried", ["boolean"]),
        attribute("tier", ["string", "number"]),
        attribute("zone", null),
      ]),
    ).toEqual([
      { key: "service_name", label: "service" },
      { key: "attr:plan", label: "plan" },
      { key: "attr:region", label: "region" },
    ]);
    // A name of spaces is a name, shown so it can be seen.
    expect(splitOptions([attribute("  ")])).toEqual([
      { key: "service_name", label: "service" },
      { key: "attr:  ", label: 'Attribute "␣␣"' },
    ]);
    expect(splitOptions(undefined)).toEqual([
      { key: "service_name", label: "service" },
    ]);
  });

  it("leaves out IDs and dates, which split nothing", () => {
    // The whole-project picker listed session.id, user.id and
    // shop.account_created beside the attributes a split can use.
    const names = [
      "channel",
      "session.id",
      "user.id",
      "shop.store_id",
      "trace_id",
      "shop.account_created",
      "created_at",
      "plan_tier",
      "tool.name",
      "gen_ai.request.model",
    ];
    expect(splitOptions(names.map((name) => attribute(name)))).toEqual([
      { key: "service_name", label: "service" },
      { key: "attr:channel", label: "channel" },
      { key: "attr:plan_tier", label: "plan_tier" },
      { key: "attr:tool.name", label: "tool.name" },
      { key: "attr:gen_ai.request.model", label: "gen_ai.request.model" },
    ]);
  });

  it.each([
    [{ response: { status: 400 } }, "Can't split by this key"],
    [{ statusCode: 503 }, "Could not be read for this window"],
    [{ response: { status: 500 } }, "Could not load this split"],
    [new Error("Network Error"), "Could not load this split"],
  ])("says %j as %s", (error, text) => {
    expect(splitErrorText(error)).toBe(text);
  });

  it("gives the model its saved key, and reads a split passed in", () => {
    const result = breakdownExplanation().result;
    expect(whereModel(result).key).toBe("service_name");
    const picked = whereModel(result, {
      segment_key: "attr:plan",
      split: planSplitResult(),
      reason: null,
    });
    expect(picked).toMatchObject({
      key: "attr:plan",
      by: "plan",
      answer: PLAN_ANSWER,
    });
    // A split by the leading change's own attribute is still left out.
    expect(
      whereModel(result, {
        segment_key: "attr:gen_ai.prompt.template.version",
        split: planSplitResult(),
        reason: null,
      }),
    ).toBeNull();
  });
});

describe("The Split by tooltip", () => {
  it("names Auto's key, and is gone once the menu opens", async () => {
    render(
      <ThemeProvider theme={theme}>
        <SplitPicker projectId="p1" autoWord="channel" onPick={vi.fn()} />
      </ThemeProvider>,
    );
    const button = screen.getByRole("button", { name: "Split by: Auto" });
    fireEvent.mouseOver(button);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Auto: by channel",
    );
    fireEvent.click(button);
    const menu = screen.getByRole("menu");
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    // Hovering the button again while the menu is open shows nothing over it.
    fireEvent.mouseOver(button);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
    });
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(
      within(menu).getByRole("menuitem", { name: /^Auto/ }),
    ).toBeInTheDocument();
    // Picking closes the menu, and that hover does not bring the tooltip
    // back over the rows below.
    fireEvent.click(within(menu).getByRole("menuitem", { name: /^Auto/ }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(screen.queryByRole("tooltip")).toBeNull();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
    });
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("does not come back after a click quicker than the hover delay", async () => {
    render(
      <ThemeProvider theme={theme}>
        <SplitPicker projectId="p1" autoWord="channel" onPick={vi.fn()} />
      </ThemeProvider>,
    );
    const button = screen.getByRole("button", { name: "Split by: Auto" });
    // The click lands before the hover's delay runs out, as a recorder's does.
    fireEvent.mouseOver(button);
    fireEvent.click(button);
    const menu = screen.getByRole("menu");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
    });
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.click(within(menu).getByRole("menuitem", { name: /^Auto/ }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
