import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  readQuery: vi.fn(() => new Promise(() => {})),
  endpoints: {
    project: {
      insightsConfigs: () => "/tracer/insights/configs/",
      insightsConfig: (id) => `/tracer/insights/configs/${id}/`,
      insightsRuns: () => "/tracer/insights/runs/",
      insightsRun: (id) => `/tracer/insights/runs/${id}/`,
      insightsRunUnits: (id) => `/tracer/insights/runs/${id}/units/`,
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));

// The edit drawer's filter bar and attribute editor are not under test here.
vi.mock("src/sections/projects/ScopeFilterBar", () => ({
  default: () => null,
}));
vi.mock("../NewReportTune", () => ({ AttributesEditor: () => null }));

import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import Findings from "../Findings";
import Highlights from "../Highlights";
import ReportRail from "../ReportRail";
import { ReportBody, ReportHeader } from "../ReportPage";
import { buildPreviewIndex, buildRefIndex } from "../insightsCitations";
import { formatWhen } from "../insightsFormat";
import { ReportProvider } from "../reportContext";
import runFixture from "./fixtures/run_sessions_failures.json";

const HUB = { inHub: true, projectId: "p1", setProject: () => {} };

function renderIn(ui, { hub = false } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  const tree = (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
  return render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {tree}
      </InsightsHubContext.Provider>
    ) : (
      tree
    ),
  );
}

const CATEGORIES = [
  { id: "a", name: "Ignored request", level: 1 },
  { id: "b", name: "False claims", level: 1 },
  { id: "c", name: "Billing", level: 1 },
];

const SUMMARY = {
  findings: [
    {
      headline: "13 of 24 (54%) ignored the request (#1)",
      detail: "The agent repeated generic advice in every reply.",
      action: "Hand off after one explicit request.",
      severity: "high",
      category_ids: ["a", "b", "c"],
      refs: [{ ref: 1, unit_id: "u1" }],
    },
    {
      headline: "6 (25%) said refunded after the tool declined",
      detail: "",
      action: "",
      severity: "medium",
      category_ids: ["b"],
      refs: [],
    },
  ],
  highlights: [1, 2, 3, 4, 5].map((n) => ({
    ref: n,
    unit_id: `u${n}`,
    category_id: n % 2 ? "a" : "b",
    title: `Example title ${n}`,
    reason: `Picked because of reason ${n}`,
    quote: `Quote number ${n}`,
  })),
  verification: { numbers: true, quotes: false },
};

const contextFor = (summary, overrides = {}) => ({
  categoriesById: new Map(CATEGORIES.map((c) => [c.id, c])),
  colorOf: () => undefined,
  refIndex: buildRefIndex(summary),
  previews: buildPreviewIndex(summary),
  runId: "run-1",
  unit: "sessions",
  openCategory: vi.fn(),
  openExample: vi.fn(),
  ...overrides,
});

const renderWithReport = (ui, { hub = false, summary = SUMMARY } = {}) => {
  const report = contextFor(summary);
  renderIn(<ReportProvider value={report}>{ui}</ReportProvider>, { hub });
  return report;
};

afterEach(() => {
  vi.clearAllMocks();
});

describe("Findings in the hub", () => {
  it("shows each finding as one line with one chip and no severity dot", () => {
    renderWithReport(<Findings summary={SUMMARY} />, { hub: true });
    expect(screen.queryAllByRole("img", { name: /severity/i })).toHaveLength(0);
    expect(screen.getByText(/ignored the request/)).toBeInTheDocument();
    // One chip per finding: the first finding's other categories are not
    // shown, and nothing counts them.
    expect(screen.getAllByText("Ignored request")).toHaveLength(1);
    expect(screen.getAllByText("False claims")).toHaveLength(1);
    expect(screen.queryByText("Billing")).toBeNull();
    expect(screen.queryByText(/^\+\d+ more$/)).toBeNull();
    // Citations stay on the line.
    expect(
      screen.getByRole("button", { name: "Open example 1" }),
    ).toBeInTheDocument();
    // The detail and the fix wait behind the chevron.
    expect(screen.queryByText(/repeated generic advice/)).toBeNull();
    expect(
      screen.queryByText("Hand off after one explicit request."),
    ).toBeNull();
    // What the findings were checked against moves to the method popover.
    expect(screen.queryByText(/findings checked/)).toBeNull();
    expect(screen.queryByText(/to preview an example/)).toBeNull();
  });

  it("opens the detail and the fix when the row is clicked", () => {
    renderWithReport(<Findings summary={SUMMARY} />, { hub: true });
    // Only the finding with something to open is a toggle.
    const rows = screen.getAllByRole("button", { expanded: false });
    expect(rows).toHaveLength(1);
    fireEvent.click(rows[0]);
    expect(rows[0]).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/repeated generic advice/)).toBeInTheDocument();
    expect(
      screen.getByText("Hand off after one explicit request."),
    ).toBeInTheDocument();
    fireEvent.click(rows[0]);
    expect(rows[0]).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText(/repeated generic advice/)).toBeNull();
  });

  it("toggles from the keyboard, but not from the chip inside the row", () => {
    const report = renderWithReport(<Findings summary={SUMMARY} />, {
      hub: true,
    });
    const [row] = screen.getAllByRole("button", { expanded: false });
    fireEvent.keyDown(row, { key: "Enter" });
    expect(row).toHaveAttribute("aria-expanded", "true");
    const chip = within(row).getByRole("button", { name: "Ignored request" });
    fireEvent.keyDown(chip, { key: "Enter" });
    expect(row).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(chip);
    expect(report.openCategory).toHaveBeenCalledWith("a");
    expect(row).toHaveAttribute("aria-expanded", "true");
  });

  it("still warns when the findings could not be confirmed", () => {
    const unconfirmed = { ...SUMMARY, verified: false };
    renderWithReport(<Findings summary={unconfirmed} />, {
      hub: true,
      summary: unconfirmed,
    });
    expect(
      screen.getByText(
        "These findings could not be confirmed against the report's statistics",
      ),
    ).toBeInTheDocument();
  });

  it("says what could not be checked, and is quiet when all was", () => {
    const checks = (findings, highlights) => ({
      ...SUMMARY,
      checks: { status: "incomplete", unchecked: { findings, highlights } },
    });
    const open = checks(2, 1);
    renderWithReport(<Findings summary={open} />, { hub: true, summary: open });
    expect(
      screen.getByText(
        "2 findings and 1 highlight could not be checked in full against the cited examples. What was not checked is left out.",
      ),
    ).toBeInTheDocument();
    cleanup();
    renderWithReport(<Findings summary={checks(0, 0)} />, { hub: true });
    expect(screen.queryByText(/could not be checked/)).toBeNull();
  });

  it("keeps the Observe layout outside the hub", () => {
    renderWithReport(<Findings summary={SUMMARY} />);
    expect(
      screen.getByRole("img", { name: "High severity" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/repeated generic advice/)).toBeInTheDocument();
    expect(
      screen.getByText("Hand off after one explicit request."),
    ).toBeInTheDocument();
    expect(screen.getByText("+1 more")).toBeInTheDocument();
    expect(
      screen.getByText(/2 findings checked against the report's statistics/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { expanded: false })).toBeNull();
  });
});

describe("Highlights in the hub", () => {
  const cards = () =>
    screen.getAllByRole("button", { name: /^Open example: / });

  it("shows three cards, then all of them", () => {
    renderWithReport(<Highlights highlights={SUMMARY.highlights} />, {
      hub: true,
    });
    expect(
      screen.getByRole("heading", { name: "Highlights" }),
    ).toBeInTheDocument();
    expect(cards()).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Show all 5" }));
    expect(cards()).toHaveLength(5);
    fireEvent.click(screen.getByRole("button", { name: "Show 3" }));
    expect(cards()).toHaveLength(3);
  });

  it("has no Show all with three highlights or fewer", () => {
    renderWithReport(
      <Highlights highlights={SUMMARY.highlights.slice(0, 3)} />,
      { hub: true },
    );
    expect(cards()).toHaveLength(3);
    expect(screen.queryByRole("button", { name: /^Show/ })).toBeNull();
  });

  it("shows a title, a citation and a quote, and the whole card opens the example", () => {
    const report = renderWithReport(
      <Highlights highlights={SUMMARY.highlights} />,
      { hub: true },
    );
    const [first] = cards();
    expect(within(first).getByText("Example title 1")).toBeInTheDocument();
    expect(within(first).getByText(/Quote number 1/)).toBeInTheDocument();
    expect(
      within(first).getByRole("button", { name: "Open example 1" }),
    ).toBeInTheDocument();
    // No reason paragraph, category row or buttons on the card.
    expect(screen.queryByText("Picked because of reason 1")).toBeNull();
    expect(screen.queryByRole("button", { name: "View category" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open example" })).toBeNull();
    fireEvent.click(first);
    expect(report.openExample).toHaveBeenCalledWith("u1");
    fireEvent.keyDown(cards()[1], { key: "Enter" });
    expect(report.openExample).toHaveBeenCalledWith("u2");
  });

  it("names why it was picked and its category in the title's tooltip", async () => {
    renderWithReport(<Highlights highlights={SUMMARY.highlights} />, {
      hub: true,
    });
    fireEvent.mouseOver(screen.getByText("Example title 1"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Picked because of reason 1");
    expect(tip).toHaveTextContent("Ignored request");
  });

  // The design's titles are rewritten short ("Offer repeated, cancel
  // ignored"), not cut mid-phrase; a cut stays the fallback.
  it("shows a highlight's short title, the full one leading its tooltip", async () => {
    const [first, ...rest] = SUMMARY.highlights;
    renderWithReport(
      <Highlights
        highlights={[
          {
            ...first,
            title: "Asked to cancel and got the retention offer three times",
            short_title: "Offer repeated, cancel ignored",
          },
          ...rest,
        ]}
      />,
      { hub: true },
    );
    const title = screen.getByText("Offer repeated, cancel ignored");
    fireEvent.mouseOver(title);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Asked to cancel and got the retention offer three times · /,
    );
  });

  it("keeps the Observe grid outside the hub", () => {
    renderWithReport(<Highlights highlights={SUMMARY.highlights} />);
    expect(
      screen.getByRole("button", { name: "Hide highlighted examples" }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Open example" }),
    ).toHaveLength(5);
    expect(screen.getByText("Picked because of reason 1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Show all/ })).toBeNull();
  });
});

describe("Report body in the hub", () => {
  const run = {
    ...runFixture.result,
    result: { ...runFixture.result.result, categories: [] },
  };
  const config = {
    id: "cfg-1",
    name: "Why sessions went unresolved",
    unit: "sessions",
    lens: "failures",
    question: "Where does the agent fall short?",
  };
  const renderBody = (options) =>
    renderIn(
      <ReportBody
        config={config}
        run={run}
        lens="failures"
        methodOpen={false}
        onMethod={() => {}}
      />,
      options,
    );

  it("drops the question heading and puts the method behind an ⓘ", async () => {
    renderBody({ hub: true });
    expect(
      screen.queryByRole("heading", {
        name: "Where does the agent fall short?",
      }),
    ).toBeNull();
    const meta = screen.getByTestId("report-run-meta");
    expect(meta.textContent).toMatch(
      /^108 sessions · 72 with a failure, from 39 users · /,
    );
    expect(meta.textContent).not.toMatch(/sampled of|analysed/);
    const info = screen.getByRole("button", {
      name: "How this report was made",
    });
    expect(info).toHaveAttribute("aria-haspopup", "dialog");
    fireEvent.click(info);
    const dialog = await screen.findByRole("dialog", {
      name: "How this report was made",
    });
    // The design's short Checks line, with what was dropped ("3 findings
    // verified · 0 dropped"); it was the long line under Observe's findings.
    expect(within(dialog).getByText("Checks")).toBeInTheDocument();
    expect(
      within(dialog).getByText("5 findings checked · 0 dropped"),
    ).toBeInTheDocument();
  });

  it("names the checks in the ⓘ's tooltip", () => {
    renderBody({ hub: true });
    expect(
      screen.getByRole("button", { name: "How this report was made" }),
    ).toHaveAttribute(
      "title",
      "How this report was made · 5 findings checked · 0 dropped",
    );
  });

  it("keeps the question, the full meta line and the method card on Observe", () => {
    renderBody();
    expect(
      screen.getByRole("heading", {
        name: "Where does the agent fall short?",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText(/108 sessions sampled of 108/)).toBeInTheDocument();
    expect(screen.queryByTestId("report-run-meta")).toBeNull();
    const method = screen.getByRole("button", {
      name: "How this report was made",
    });
    expect(method).toHaveAttribute("aria-expanded", "false");
    expect(method).not.toHaveAttribute("aria-haspopup");
  });
});

describe("Report header in the hub", () => {
  const config = {
    id: "cfg-1",
    name: "Why sessions went unresolved",
    unit: "sessions",
    lens: "failures",
    question: "Where does the agent fall short?",
    has_taxonomy: true,
  };
  const run = { id: "run-1", status: "completed", settings: {} };
  const renderHeader = (options) =>
    renderIn(
      <ReportHeader
        config={config}
        run={run}
        onRunNow={() => {}}
        onEdit={() => {}}
        onRediscover={() => {}}
        onDelete={() => {}}
        onDetails={() => {}}
      />,
      options,
    );

  it("has no Details link and shows the question as the name's tooltip", () => {
    renderHeader({ hub: true });
    expect(screen.queryByRole("button", { name: "Details" })).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: config.name }),
    ).toHaveAttribute("title", config.question);
  });

  it("keeps the Details link on the Observe page", () => {
    renderHeader();
    expect(screen.getByRole("button", { name: "Details" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { level: 1, name: config.name }),
    ).toHaveAttribute("title", `${config.name} · click to rename`);
  });
});

describe("Reports rail in the hub", () => {
  const config = {
    id: "cfg-1",
    name: "What people ask",
    unit: "sessions",
    lens: "usage",
    question: "What are people asking for?",
    taxonomy: {
      tops: [
        { id: "c1", name: "Refunds", level: 1 },
        { id: "c2", name: "Order status", level: 1 },
      ],
    },
    latest_run: {
      id: "run-1",
      status: "completed",
      stage: "done",
      created_at: "2026-11-20T10:00:00Z",
      finished_at: "2026-11-20T10:05:00Z",
      sample_size: 100,
      analysed_count: 100,
      distribution: [
        {
          category_id: "c1",
          name: "Refunds",
          count: 60,
          share: 0.6,
          status: "active",
        },
        {
          category_id: "c2",
          name: "Order status",
          count: 40,
          share: 0.4,
          status: "active",
        },
      ],
      scope: { label: "All" },
    },
  };
  const renderRail = (options) =>
    renderIn(
      <ReportRail
        configsQuery={{ data: [config], isLoading: false, isError: false }}
        selectedId={config.id}
        onToggle={() => {}}
        onNew={() => {}}
        onOpen={() => {}}
        onRerun={() => {}}
        onDeleted={() => {}}
      />,
      options,
    );

  it("moves the card's caption into its title's tooltip and keeps numbers only", () => {
    renderRail({ hub: true });
    expect(screen.queryByText(/· Last run /)).toBeNull();
    expect(screen.getByText(config.name).getAttribute("title")).toMatch(
      /· Last run /,
    );
    const foot = screen.getByText("100 of 100 sessions");
    expect(foot).toHaveAttribute("title", "100 of 100 sessions analysed");
    // The day and time it ran tell it from another report of the same name.
    const ran = formatWhen(config.latest_run.finished_at);
    expect(ran).toMatch(/^Nov \d+, \d+:\d+ [AP]M$/);
    expect(screen.getByText(ran)).toHaveAttribute("title", "Last run Nov 20");
  });

  // A Failures report's card said it had analysed its failing sessions only.
  it("counts those its lens left out among the analysed", () => {
    const { analysed_count, excluded_count } = config.latest_run;
    Object.assign(config.latest_run, {
      analysed_count: 60,
      excluded_count: 38,
    });
    renderRail({ hub: true });
    expect(screen.getByText("98 of 100 sessions")).toBeVisible();
    Object.assign(config.latest_run, { analysed_count, excluded_count });
  });

  // As the design: a renamed report's card still says what it asks.
  it("puts the full question, not the name, first in the title's tooltip", () => {
    renderRail({ hub: true });
    const title = screen.getByText(config.name).getAttribute("title");
    expect(title.split("\n")[0]).toBe(config.question);
  });

  it("has no icon shortcuts beside the templates", async () => {
    renderRail({ hub: true });
    expect(
      await screen.findByText("Start from a template"),
    ).toBeInTheDocument();
    const rail = within(screen.getByRole("navigation", { name: "Reports" }));
    expect(
      rail.queryByRole("link", {
        name: "Ask a yes/no or category question for every session",
      }),
    ).toBeNull();
    expect(rail.queryByRole("link", { name: /in Topics$/ })).toBeNull();
  });

  it("keeps the caption and the analysed count on the Observe page", () => {
    renderRail();
    expect(screen.getByText(/· Last run /)).toBeInTheDocument();
    expect(screen.getByText(config.name)).toHaveAttribute("title", config.name);
    expect(
      screen.getByText("100 of 100 sessions analysed"),
    ).toBeInTheDocument();
  });
});
