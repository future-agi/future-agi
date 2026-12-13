import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { createLiveCohorts } from "../../live/liveCohort";
import { liveTopicPath } from "../../live/liveModel";
import LiveTopicDetail from "../LiveTopicDetail";

const h = vi.hoisted(() => ({
  mode: "model",
  whyOn: true,
  detail: vi.fn(),
  sessions: vi.fn(),
  why: vi.fn(),
  plan: vi.fn(),
  units: vi.fn(),
  chart: vi.fn(),
  filter: vi.fn(),
  filterMounts: 0,
}));
vi.mock("../../api/configApi", () => ({
  useTopicsConfig: () => ({ data: { reading_mode: h.mode, unit: "sessions" } }),
}));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: h.whyOn, projectId: "p1" }),
}));
vi.mock("../../api/topicApi", () => ({
  useTopicDetail: h.detail,
  fetchTopicUnits: h.units,
}));
vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: h.sessions,
  useTranscript: () => ({ isLoading: true }),
}));
vi.mock("../TopicFixPlan", () => ({
  default: (props) => {
    h.plan(props);
    return <section aria-label="Close the loop" />;
  },
}));
vi.mock("../CloseLoop", () => ({ CLOSE_LOOP_ID: "fix-plan" }));
vi.mock("../../../why/TopicWhyButton", () => ({
  default: (props) => {
    h.why(props);
    return <button type="button">Explain change</button>;
  },
}));
vi.mock("../../TopicDetailSummary", () => ({
  DetailChart: (props) => {
    h.chart(props);
    return <section aria-label="Resolution rate over time" />;
  },
}));
vi.mock("../../TopicsScope", async (importOriginal) => {
  const { useEffect } = await import("react");
  return {
    ...(await importOriginal()),
    ScopeFilter: (props) => {
      h.filter(props);
      useEffect(() => {
        h.filterMounts += 1;
      }, []);
      return null;
    },
  };
});
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const DAY = 86400000;
const range = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const series = Array.from({ length: 14 }, (_, i) => ({
  date: new Date(Date.UTC(2026, 10, 18 + i)).toISOString().slice(0, 10),
  sessions: 900,
  measure: i < 7 ? 0.92 : 0.61,
}));
const metrics = [
  {
    id: "sessions",
    label: "Sessions",
    value: 12480,
    previous: 11774,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "measure",
    label: "Resolution rate",
    value: 0.61,
    previous: 0.92,
    delta: -0.31,
    significant: true,
    unit: "pct",
    higher_is_better: true,
    why: { explanation_id: "e1", clickable: true },
  },
  {
    id: "users",
    label: "Users",
    value: 10395,
    previous: 9806,
    delta: 0.06,
    significant: false,
    unit: "count",
    higher_is_better: true,
  },
  {
    id: "escalated",
    label: "Escalated",
    value: 387,
    previous: 380,
    delta: 0.01,
    significant: false,
    unit: "count",
    delta_unit: "pct",
    higher_is_better: false,
    hint: "3% of this topic",
  },
  {
    id: "cost_per_session",
    label: "Cost per session",
    value: 0.049,
    previous: 0.042,
    delta: 0.17,
    significant: true,
    unit: "usd",
    higher_is_better: false,
  },
];
const panelRow = {
  field: "tenant",
  fieldType: "string",
  apiColType: "SPAN_ATTRIBUTE",
  operator: "equals",
  value: "private-filter",
};

function detail({ topic, ...rest } = {}) {
  return {
    topic: {
      id: "t1",
      lens: "want",
      name: "Refund status",
      sessions: 12480,
      chips: ["got_worse", "no_tool"],
      why: { explanation_id: "e1", clickable: true },
      ...topic,
    },
    lens: { id: "want", name: "What users want" },
    unit: "sessions",
    unit_label: { one: "session", many: "sessions" },
    metrics,
    series,
    markers: [
      {
        id: "m0",
        name: "Prompt v2.3",
        at: "2026-11-19T09:00:00+00:00",
        kind: "release",
        attributed: false,
      },
      {
        id: "m1",
        name: "Prompt v2.4",
        at: "2026-11-24T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
      {
        id: "m2",
        name: "Before the chart",
        at: "2026-10-01T10:00:00+00:00",
        kind: "release",
        attributed: true,
        rule: "rate_gap",
      },
    ],
    alert: null,
    subtopics: [],
    concentration: [],
    story: "default",
    ...rest,
  };
}

function Where() {
  const { search } = useLocation();
  return <output data-testid="where">{search}</output>;
}
const search = () =>
  new URLSearchParams(screen.getByTestId("where").textContent);

function mount({ store, cohort, start = range.start, end = range.end } = {}) {
  const liveCohorts = store ?? createLiveCohorts("p1", "ws");
  const url = liveTopicPath(
    {
      project_id: "p1",
      lens: "want",
      measure: "resolution_rate",
      compare: "prev7",
      cohort,
      start,
      end,
    },
    { id: "t1" },
  );
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route element={<Outlet context={{ liveCohorts }} />}>
            <Route
              path="/dashboard/insights/:observeId/topics/:lens/:topicId"
              element={
                <>
                  <LiveTopicDetail />
                  <Where />
                </>
              }
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
  return liveCohorts;
}

beforeEach(() => {
  vi.clearAllMocks();
  h.mode = "model";
  h.whyOn = true;
  h.filterMounts = 0;
  h.detail.mockReturnValue({ data: detail() });
  h.sessions.mockReturnValue({ data: { rows: [], total: 0 } });
  h.units.mockResolvedValue({ unit_ids: [] });
});

describe("live topic page header", () => {
  it("shows the Topics / lens / topic crumb with both levels linked", () => {
    mount();
    const crumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    const topics = within(crumb).getByRole("link", { name: "Topics" });
    expect(topics.getAttribute("href")).toContain(
      "/dashboard/insights/p1/topics?",
    );
    const lens = within(crumb).getByRole("link", { name: "What users want" });
    expect(lens.getAttribute("href")).toContain("lens=want");
    expect(lens.getAttribute("href")).toContain("days=14");
    expect(within(crumb).getByText("Refund status")).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      screen.getByRole("heading", { name: "Refund status" }),
    ).toBeVisible();
  });

  it("names the kind of topic, never how it moved", () => {
    mount();
    expect(screen.getByText("No tool")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
    expect(screen.queryByText(/got_worse/)).toBeNull();
  });

  it("names where a topic came from only while it is sorting", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: {
          chips: ["new", "from_reports"],
          first_seen_at: "2026-11-25T00:00:00+00:00",
        },
        alert: { id: "a1" },
      }),
    });
    mount();
    expect(screen.getByText("New")).toBeVisible();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("From Reports")).toBeNull();
  });

  it("keeps at most two chips", () => {
    h.detail.mockReturnValue({
      data: detail({
        topic: { chips: ["sorting", "from_reports"] },
        alert: { id: "a1" },
      }),
    });
    mount();
    expect(screen.getByText("Sorting")).toBeVisible();
    expect(screen.getByText("From Reports")).toBeVisible();
    expect(screen.queryByText("Alert on")).toBeNull();
  });

  it("shows Alert on beside the kind chip", () => {
    h.detail.mockReturnValue({
      data: detail({ topic: { chips: ["got_worse"] }, alert: { id: "a1" } }),
    });
    mount();
    expect(screen.getByText("Alert on")).toBeVisible();
    expect(screen.queryByText("Got worse")).toBeNull();
  });

  it("opens a saved explanation directly as Why it dropped", () => {
    mount();
    const why = screen.getByRole("link", { name: "Why it dropped" });
    expect(why.getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    expect(h.why).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Fix plan" })).toBeVisible();
  });

  it("links no saved explanation while explanations are off", () => {
    h.whyOn = false;
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("↓ 31").closest("a")).toBeNull();
    expect(h.why).toHaveBeenCalled();
  });

  it("offers a new explanation when none is saved", () => {
    h.detail.mockReturnValue({ data: detail({ topic: { why: null } }) });
    mount();
    expect(screen.queryByRole("link", { name: /^Why it/ })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Explain change" }),
    ).toBeVisible();
    expect(h.why).toHaveBeenCalledWith(
      expect.objectContaining({ measure: "resolution_rate", ...range }),
    );
  });

  it("keeps Ask and New report in the ⋯ menu, not the header", () => {
    mount();
    expect(screen.queryByRole("button", { name: "New report" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Ask about it" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "New report" }),
    ).toBeInTheDocument();
  });

  it("hands the topic's sessions to Ask from the ⋯ menu", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Ask about it" }));
    expect(
      await screen.findByText("No retained sessions to open."),
    ).toBeVisible();
    expect(h.units).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ ...range, limit: 1000 }),
      expect.any(AbortSignal),
    );
  });
});

describe("live topic metric strip", () => {
  it("shows each change as a short chip, coloured only when it matters", () => {
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).getByText("12,480")).toBeVisible();
    expect(within(strip).getByText("61%")).toBeVisible();
    const drop = within(strip).getByText("↓ 31");
    expect(drop.closest(".MuiChip-root")).toHaveClass("MuiChip-colorError");
    // The resolution drop opens its saved explanation.
    expect(drop.closest("a").getAttribute("href")).toBe(
      "/dashboard/insights/p1/reports/why/e1",
    );
    const cost = within(strip).getByText("↑ 17%");
    expect(cost.closest(".MuiChip-root")).toHaveClass("MuiChip-colorError");
    expect(cost.closest("a")).toBeNull();
    // Sessions and users never take a colour on this lens.
    const volume = within(strip).getAllByText("↑ 6%");
    expect(volume).toHaveLength(2);
    volume.forEach((chip) => {
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorError",
      );
      expect(chip.closest(".MuiChip-root")).not.toHaveClass(
        "MuiChip-colorSuccess",
      );
    });
    // Escalated moves by its share, in points.
    const escalated = within(strip).getByText("↑ 1");
    expect(escalated.closest(".MuiChip-root")).not.toHaveClass(
      "MuiChip-colorError",
    );
    expect(screen.queryByText(/Previous ·/)).toBeNull();
  });

  it("shows no chip when there is nothing to compare with", () => {
    h.detail.mockReturnValue({
      data: detail({
        metrics: metrics.map((cell) => ({
          ...cell,
          previous: null,
          delta: null,
        })),
      }),
    });
    mount();
    const strip = screen.getByRole("region", { name: "Topic metrics" });
    expect(within(strip).queryByText(/[↑↓]/)).toBeNull();
  });
});

describe("live topic chart", () => {
  it("draws the attributed release on the day it shipped", () => {
    mount();
    const { series: drawn, marker } = h.chart.mock.calls.at(-1)[0];
    expect(drawn).toHaveLength(14);
    expect(marker).toEqual({
      cohorts: [
        { date: "2026-11-18", label: "Before" },
        { date: "2026-11-24", label: "Prompt v2.4" },
      ],
    });
  });

  it("draws no marker when no release is attributed", () => {
    h.detail.mockReturnValue({
      data: detail({
        markers: [
          {
            id: "m1",
            name: "Prompt v2.4",
            at: "2026-11-24T10:00:00+00:00",
            attributed: false,
          },
        ],
      }),
    });
    mount();
    expect(h.chart.mock.calls.at(-1)[0].marker).toBeNull();
  });

  it("orders the sections by the topic's story", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({ data: detail({ concentration }) });
    mount();
    const after = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const plan = screen.getByRole("region", { name: "Close the loop" });
    const where = screen.getByRole("heading", { name: "Plan" });
    expect(after(chart, plan)).toBe(true);
    expect(after(plan, where)).toBe(true);
  });

  it("leads with where it happens on a silent failure", () => {
    const concentration = [
      {
        property: { key: "plan", label: "Plan" },
        kind: "measure",
        values: [{ label: "free", sessions: 40, value: 0.5, worse: true }],
      },
    ];
    h.detail.mockReturnValue({
      data: detail({ concentration, story: "silent" }),
    });
    mount();
    const chart = screen.getByRole("region", {
      name: "Resolution rate over time",
    });
    const where = screen.getByRole("heading", { name: "Plan" });
    expect(
      where.compareDocumentPosition(chart) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("live topic conversations", () => {
  it("shows the outcome, one attribute, the ask and the reply that broke", () => {
    h.sessions.mockReturnValue({
      data: {
        total: 2,
        next_cursor: null,
        rows: [
          {
            unit_id: "u1",
            started_at: "2026-11-30T10:00:00+00:00",
            outcome: "unresolved",
            chips: [{ key: "plan", label: "Plan", value: "free" }],
            ask: "Where is my refund?",
            broke_reply: "Your refund was issued.",
            broke_turn: 2,
            summary: "",
          },
          {
            unit_id: "u2",
            started_at: "2026-11-29T10:00:00+00:00",
            outcome: "resolved",
            chips: [],
            ask: "",
            broke_reply: "",
            broke_turn: null,
            summary: "Refund confirmed",
          },
        ],
      },
    });
    mount();
    expect(h.sessions).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ kind: "all", page_size: 6 }),
    );
    expect(screen.getByText("Unresolved")).toBeVisible();
    expect(screen.getByText("Resolved")).toBeVisible();
    expect(screen.getByText("free").closest(".MuiChip-root")).toHaveAttribute(
      "title",
      "Plan: free",
    );
    expect(screen.getByText("Where is my refund?")).toBeVisible();
    expect(
      screen
        .getByText("Your refund was issued.")
        .closest("[title='Broke here']"),
    ).not.toBeNull();
    expect(screen.getByText("Refund confirmed")).toBeVisible();
    fireEvent.click(screen.getByText("Where is my refund?"));
    expect(search().get("example")).toBe("u1");
  });
});

describe("live topic scope controls", () => {
  it("shows the window as a time range and moves it", () => {
    mount();
    fireEvent.click(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Past 30D" }));
    const next = search();
    expect(Date.parse(next.get("end")) - Date.parse(next.get("start"))).toBe(
      30 * DAY,
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        start: next.get("start"),
        end: next.get("end"),
      }),
    );
  });

  it("names a window that matches no preset by its dates", () => {
    mount({ start: "2026-11-20T00:00:00.000Z" });
    expect(
      screen.getByRole("button", { name: "Time range: Nov 20 – Dec 2" }),
    ).toBeVisible();
  });

  it("applies new filters as an opaque selection", () => {
    mount();
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toEqual([]);
    expect(props.unit).toBe("sessions");
    act(() => props.onApply([{ ...panelRow }]));
    const next = search();
    expect(next.get("cohort")).toMatch(/^[a-f0-9]{32}$/);
    expect(screen.getByTestId("where").textContent).not.toContain(
      "private-filter",
    );
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.objectContaining({
        cohort: next.get("cohort"),
        filters: [expect.objectContaining({ column_id: "tenant" })],
      }),
    );
    expect(screen.getByText("1 active filter")).toBeVisible();
    // The filter control stays mounted across the apply and shows the rows.
    expect(h.filterMounts).toBe(1);
    expect(h.filter.mock.calls.at(-1)[0].rows).toHaveLength(1);
    // With filters on, a saved whole-topic explanation is not offered.
    expect(screen.queryByRole("link", { name: "Why it dropped" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Explain change" }),
    ).toBeVisible();
  });

  it("keeps the scope controls while the topic loads", () => {
    h.detail.mockReturnValue({ isLoading: true });
    mount();
    expect(
      screen.getByRole("button", { name: "Time range: Past 14D" }),
    ).toBeVisible();
    expect(h.filter).toHaveBeenCalled();
  });

  it("clears the selection when the filters are removed", () => {
    const store = createLiveCohorts("p1", "ws");
    const id = store.save([{ ...panelRow }]);
    mount({ store, cohort: id });
    const props = h.filter.mock.calls.at(-1)[0];
    expect(props.rows).toHaveLength(1);
    act(() => props.onApply([]));
    expect(search().has("cohort")).toBe(false);
    expect(h.detail).toHaveBeenLastCalledWith(
      "p1",
      "t1",
      expect.not.objectContaining({ cohort: expect.anything() }),
    );
  });
});
