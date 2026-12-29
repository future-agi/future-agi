import React from "react";
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { CitedText, EvidenceQuote } from "../Citation";
import { ReportProvider } from "../reportContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../insightsApi", () => ({
  useRunUnit: vi.fn(() => ({ isLoading: false, isError: false })),
}));

const theme = createTheme({ palette: palette("light"), typography });

// A report citing six units, u1..u6; #5 carries a title to list it by.
const citedReport = () => ({
  runId: "run-1",
  unit: "sessions",
  refIndex: new Map(
    [1, 2, 3, 4, 5, 6].map((n) => [n, { unitId: `u${n}`, categoryId: "" }]),
  ),
  previews: new Map([
    [
      "u1",
      { summary: "Refund looped. The agent said it was done.", quote: "Done." },
    ],
    ["u5", { title: "Refund claimed, tool declined" }],
  ]),
  categoriesById: new Map(),
  colorOf: () => "gray",
  openExample: vi.fn(),
});

const renderCited = (ui, { inHub, report }) =>
  render(
    <ThemeProvider theme={theme}>
      <InsightsHubContext.Provider
        value={{ inHub, projectId: "project-1", setProject: () => {} }}
      >
        <ReportProvider value={report}>{ui}</ReportProvider>
      </InsightsHubContext.Provider>
    </ThemeProvider>,
  );

describe("citations in the Insights hub", () => {
  it("shows the cited unit's id in the hover card", () => {
    renderCited(<CitedText text="Refund loops (#1)." />, {
      inHub: true,
      report: citedReport(),
    });
    fireEvent.focus(screen.getByRole("button", { name: "Open example 1" }));
    expect(screen.getByTestId("citation-unit-id")).toHaveTextContent("u1");
    expect(screen.getByText("Refund looped.")).toBeInTheDocument();
  });

  it("keeps the card shut when closing the example gives the focus back", () => {
    const report = citedReport();
    renderCited(<CitedText text="Refund loops (#1)." />, {
      inHub: true,
      report,
    });
    const chip = screen.getByRole("button", { name: "Open example 1" });
    act(() => chip.focus());
    fireEvent.click(chip);
    expect(report.openExample).toHaveBeenCalledWith("u1");
    // The panel takes the focus and returns it as it closes.
    act(() => chip.blur());
    act(() => chip.focus());
    expect(screen.queryByTestId("citation-unit-id")).toBeNull();
    // Coming to the chip again opens its card.
    act(() => chip.blur());
    act(() => chip.focus());
    expect(screen.getByTestId("citation-unit-id")).toHaveTextContent("u1");
  });

  it("leaves the id out of the card outside the hub", () => {
    renderCited(<CitedText text="Refund loops (#1)." />, {
      inHub: false,
      report: citedReport(),
    });
    fireEvent.focus(screen.getByRole("button", { name: "Open example 1" }));
    expect(screen.getByText("Refund looped.")).toBeInTheDocument();
    expect(screen.queryByTestId("citation-unit-id")).toBeNull();
  });

  const foldedIn = (inHub, report) =>
    renderCited(
      <CitedText
        text="The agent keeps calling a declined refund complete. #1 #2 #3 #4 #5 #6"
        hiddenRefs={new Set([5, 6])}
        moreRefs={[5, 6]}
        component="p"
      />,
      { inHub, report },
    ).container.querySelector("p");

  it("opens 'More cited conversations' from +N, listing the hidden refs", () => {
    const report = citedReport();
    const line = foldedIn(true, report);
    // The hub names +N as the design's tip does.
    const more = within(line).getByRole("button", {
      name: "2 more cited conversations",
    });
    expect(more).toHaveAttribute("aria-haspopup", "menu");
    fireEvent.click(more);

    const menu = screen.getByRole("menu", { name: "More cited conversations" });
    expect(screen.getByText("More cited conversations")).toBeInTheDocument();
    const items = within(menu).getAllByRole("menuitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("#5");
    expect(items[0]).toHaveTextContent("Refund claimed, tool declined");
    expect(items[1]).toHaveTextContent("#6");
    expect(items[1]).toHaveTextContent("u6");
    // The hidden refs are listed, not set out in the line (the open menu
    // hides the page from the accessibility tree, so look past that).
    expect(
      within(line).queryByRole("button", {
        name: "Open example 5",
        hidden: true,
      }),
    ).toBeNull();

    fireEvent.click(items[0]);
    expect(report.openExample).toHaveBeenCalledWith("u5");
  });

  it("names the +N list after the report's unit", () => {
    const line = foldedIn(true, { ...citedReport(), unit: "users" });
    fireEvent.click(
      within(line).getByRole("button", { name: "2 more cited users" }),
    );
    expect(
      screen.getByRole("menu", { name: "More cited users" }),
    ).toBeInTheDocument();
  });

  it("sets the hidden refs out in the line outside the hub", () => {
    const line = foldedIn(false, citedReport());
    fireEvent.click(
      within(line).getByRole("button", { name: "Show 2 more examples" }),
      { detail: 1 },
    );
    expect(screen.queryByRole("menu")).toBeNull();
    expect(
      within(line).getByRole("button", { name: "Open example 5" }),
    ).toBeInTheDocument();
  });
});

describe("CitedText", () => {
  it.each([
    "Refund loops. See #1, #3, #5, #6, #7, #8, #9, #10.",
    "Refund loops. See (#1, #3, #5, #6, #7), #8, #9, #10.",
    "Refund loops. See (#1, #3, #5, #6, #7) and #8; #9 & #10.",
  ])("leaves no stray separators where folded refs were: %s", (prose) => {
    const hidden = [7, 8, 9, 10];
    const { container } = render(
      <ThemeProvider theme={theme}>
        <CitedText
          text={prose}
          hiddenRefs={new Set(hidden)}
          moreRefs={hidden}
        />
      </ThemeProvider>,
    );
    const text = container.textContent.replace(/\s+/g, " ");
    expect(text).toContain("+4");
    expect(text).not.toMatch(/,\s*,/);
    expect(text.trim()).toMatch(/\+4\.$/);
  });

  const folded = () =>
    render(
      <ThemeProvider theme={theme}>
        <CitedText
          text="The agent keeps calling a declined refund complete. #1 #2 #3 #4 #5 #6"
          hiddenRefs={new Set([5, 6])}
          moreRefs={[5, 6]}
          component="p"
        />
      </ThemeProvider>,
    ).container.querySelector("p");

  it("sets folded refs out in the line on a click, not over the text", () => {
    const line = folded();
    fireEvent.click(
      within(line).getByRole("button", { name: /2 more examples/ }),
      { detail: 1 },
    );
    // In the paragraph's own flow, where "+2" was, free to wrap; no
    // floating card holds them.
    const chips = ["Open example 5", "Open example 6"].map((name) =>
      within(line).getByRole("button", { name }),
    );
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(within(line).queryByText("+2")).toBeNull();
    expect(getComputedStyle(chips[0].parentElement).whiteSpace).toBe("normal");
    // A mouse click leaves focus where the pointer is.
    expect(chips[0]).not.toHaveFocus();
  });

  it("moves focus to the first ref set out when opened from the keyboard", () => {
    const line = folded();
    const more = within(line).getByRole("button", {
      name: "Show 2 more examples",
    });
    more.focus();
    // Enter or Space on a button clicks it with no pointer detail.
    fireEvent.click(more, { detail: 0 });
    expect(
      within(line).getByRole("button", { name: "Open example 5" }),
    ).toHaveFocus();
  });
});

describe("EvidenceQuote", () => {
  const shown = (quote) =>
    render(
      <ThemeProvider theme={theme}>
        <EvidenceQuote quote={quote} />
      </ThemeProvider>,
    ).container.querySelector("blockquote");

  it("wraps words the agent said in quote marks", () => {
    const block = shown("Yes, the export is running.");
    expect(block.textContent).toBe("“Yes, the export is running.”");
    expect(getComputedStyle(block).fontStyle).toBe("italic");
  });

  it.each([
    ['"status": "failed"'],
    ['{"sent": true, "expires_minutes": 30}'],
    ["[1, 2]"],
  ])("shows a JSON fragment as written, as code: %s", (quote) => {
    const block = shown(quote);
    expect(block.textContent).toBe(quote);
    // Set as code: upright and as laid out (jsdom can't read the font
    // stack itself).
    expect(getComputedStyle(block).fontStyle).toBe("normal");
    expect(getComputedStyle(block).whiteSpace).toBe("pre-wrap");
  });

  it("doesn't add quote marks to a quote that carries its own", () => {
    expect(shown("“Cancel it,” I said.”").textContent).toBe(
      "“Cancel it,” I said.”",
    );
    expect(shown('"Cancel it now"').textContent).toBe('"Cancel it now"');
  });
});
