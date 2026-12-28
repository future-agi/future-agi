import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import Findings from "../Findings";
import { ReportProvider } from "../reportContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../insightsApi", () => ({ useRunUnit: vi.fn(() => ({})) }));

const theme = createTheme({ palette: palette("light"), typography });

const report = {
  runId: "run-1",
  categoriesById: new Map(),
  refIndex: new Map(),
  previews: new Map(),
  colorOf: () => "gray",
  openCategory: () => {},
  openExample: () => {},
};

// In the summary's order: low, high, then medium (no detail to open).
const summary = {
  findings: [
    { headline: "Low one", detail: "Low detail.", severity: "low" },
    {
      headline: "High one",
      detail: "High detail.",
      action: "Fix the high one.",
      severity: "high",
    },
    { headline: "Medium one", severity: "medium" },
  ],
};

// `result.engine` of a run on the Insights agent's v1 and v2 contracts, and
// verdicts whose two fields disagree.
const V1 = { kind: "omega", contract: "insights-agent/v1" };
const V2 = { kind: "omega", contract: "insights-agent/v2" };
const PASSED_BY_STATUS = { status: "verified", model_verifier: "failed" };
const FAILED_BY_STATUS = { status: "failed", model_verifier: "passed" };

const renderFindings = ({ inHub, data = summary, engine }) =>
  render(
    <ThemeProvider theme={theme}>
      <InsightsHubContext.Provider
        value={{ inHub, projectId: "project-1", setProject: () => {} }}
      >
        <ReportProvider value={report}>
          <Findings summary={data} engine={engine} />
        </ReportProvider>
      </InsightsHubContext.Provider>
    </ThemeProvider>,
  );

// In the hub a finding with more to say opens from its row (a button with
// aria-expanded), not from a "Show details" chevron.
const expanders = (expanded) => screen.queryAllByRole("button", { expanded });

const headlines = () =>
  within(screen.getByRole("list"))
    .getAllByRole("listitem")
    .map((item) => item.textContent);

describe("Findings in the Insights hub", () => {
  it("puts the most severe finding first", () => {
    renderFindings({ inHub: true });
    const rows = headlines();
    expect(rows[0]).toContain("High one");
    expect(rows[1]).toContain("Medium one");
    expect(rows[2]).toContain("Low one");
    expect(rows[0].startsWith("1")).toBe(true);
  });

  it("keeps the detail and the fix behind the expander", () => {
    renderFindings({ inHub: true });
    expect(screen.queryByText("High detail.")).toBeNull();
    expect(screen.queryByText("Fix the high one.")).toBeNull();
    // Only findings with more to say can be opened.
    const toggles = expanders(false);
    expect(toggles).toHaveLength(2);
    expect(toggles[0]).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(toggles[0]);
    expect(screen.getByText("High detail.")).toBeInTheDocument();
    expect(screen.getByText("Fix the high one.")).toBeInTheDocument();
    expect(screen.queryByText("Low detail.")).toBeNull();
    const [hide] = expanders(true);
    expect(hide).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(hide);
    expect(screen.queryByText("High detail.")).toBeNull();
  });

  it("gives the headline the line in a narrow list, its category under it", () => {
    renderFindings({ inHub: true });
    const [row] = expanders(false);
    const list = screen.getByRole("region", { name: "Findings" });
    const headline = screen.getByText("High one");
    const category = row.querySelector("[data-finding-category]");
    // jsdom lays nothing out, so this reads the rules the list is given.
    const css = Array.from(document.querySelectorAll("style[data-emotion]"))
      .map((style) => style.textContent)
      .join("\n");
    const own = (el) =>
      [...el.classList]
        .filter((name) => name.startsWith("css-"))
        .map((name) => name.replace(/[^\w-]/g, "\\$&"))
        .join("|");
    const base = (el) =>
      css.match(new RegExp(`(^|[}\\s])\\.(${own(el)})\\{[^}]*\\}`))?.[0];
    const wide = (el, rule) =>
      new RegExp(
        `@container \\(min-width: ?640px\\)\\{\\.(${own(el)})\\{([^}]*;)?${rule}`,
      );
    expect(base(list)).toMatch(/container-type:inline-size/);
    expect(base(row)).toMatch(
      /grid-template-columns:20px minmax\(0, ?1fr\) 28px/,
    );
    expect(base(category)).toMatch(/grid-row:2/);
    expect(base(headline)).toMatch(/-webkit-line-clamp:3/);
    // Beside it, on one line, once the list has room for both.
    expect(css).toMatch(wide(row, "grid-template-columns:20px minmax"));
    expect(css).toMatch(wide(category, "([^}]*;)?grid-row:1"));
    expect(css).toMatch(wide(headline, "([^}]*;)?white-space:nowrap"));
  });

  it("shows a detail-only finding's first sentence while collapsed", () => {
    renderFindings({
      inHub: true,
      data: {
        findings: [
          {
            headline: "",
            detail: "Refunds stall at lookup. Most retried twice.",
            severity: "high",
          },
          { headline: "", detail: "Only one sentence here.", severity: "low" },
        ],
      },
    });
    // Before any click, each row says something.
    const rows = headlines();
    expect(rows[0]).toContain("Refunds stall at lookup.");
    expect(rows[0]).not.toContain("Most retried twice.");
    expect(rows[1]).toContain("Only one sentence here.");
    // Only the finding with more than its first sentence opens.
    const toggles = expanders(false);
    expect(toggles).toHaveLength(1);

    fireEvent.click(toggles[0]);
    expect(screen.getByText("Most retried twice.")).toBeInTheDocument();
    expect(screen.getAllByText(/Refunds stall at lookup\./)).toHaveLength(1);
  });

  it("leaves the checks line to the method note unless it warns", () => {
    renderFindings({ inHub: true });
    expect(screen.queryByText(/findings checked against/)).toBeNull();
  });

  it("keeps the warning when the findings could not be confirmed", () => {
    renderFindings({ inHub: true, data: { ...summary, verified: false } });
    expect(screen.getByText(/could not be confirmed/)).toBeInTheDocument();
    expect(screen.queryByText(/to preview an example/)).toBeNull();
  });

  // The warning sits under shown findings, so a failed v2 verdict here checks
  // how the line reads it rather than a report the v2 writer stores.
  it.each([
    ["a v1 report", PASSED_BY_STATUS, V1, true],
    ["a v1 report", FAILED_BY_STATUS, V1, false],
    ["a v2 report", PASSED_BY_STATUS, V2, false],
    ["a v2 report", FAILED_BY_STATUS, V2, true],
  ])("warns on %s by its verdict: %j", (_case, verdict, engine, warns) => {
    renderFindings({
      inHub: true,
      engine,
      data: { ...summary, verification: verdict },
    });
    expect(screen.queryAllByText(/could not be confirmed/)).toHaveLength(
      warns ? 1 : 0,
    );
  });
});

describe("Findings outside the hub", () => {
  it("keeps the summary's order and shows every detail", () => {
    renderFindings({ inHub: false });
    const rows = headlines();
    expect(rows[0]).toContain("Low one");
    expect(rows[1]).toContain("High one");
    expect(rows[2]).toContain("Medium one");
    expect(screen.getByText("Low detail.")).toBeInTheDocument();
    expect(screen.getByText("High detail.")).toBeInTheDocument();
    expect(screen.getByText("Fix the high one.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show details" })).toBeNull();
    expect(
      screen.getByText(/3 findings checked against the report's statistics/),
    ).toBeInTheDocument();
  });

  it.each([true, false])(
    "says findings could not be verified when empty after v2 rejection (inHub=%s)",
    (inHub) => {
      renderFindings({
        inHub,
        engine: V2,
        data: {
          findings: [],
          verification: { status: "failed" },
          unverified: [{ headline: "Held back" }],
        },
      });
      expect(
        screen.getByText(
          /findings could not be verified and were held back\. The categories below are complete\./i,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/found nothing it could state/i)).toBeNull();
    },
  );

  it("keeps the empty-run message when an empty summary passed verification", () => {
    renderFindings({
      inHub: true,
      engine: V2,
      data: { findings: [], verification: { status: "verified" } },
    });
    expect(
      screen.getByText(/The summary found nothing it could state with numbers/),
    ).toBeInTheDocument();
  });
});
