import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { CitedText } from "../Citation";
import {
  buildPreviewIndex,
  buildRefIndex,
  citedNoun,
} from "../insightsCitations";
import { ReportProvider } from "../reportContext";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// Every cited unit here carries its preview, so none is read on hover.
vi.mock("../insightsApi", () => ({
  useRunUnit: () => ({ data: undefined, isLoading: false, isError: false }),
}));

const theme = createTheme({ palette: palette("light"), typography });
const HUB = { inHub: true, projectId: "p1", setProject: () => {} };

const SUMMARY = {
  highlights: [1, 2, 3, 4, 5, 6].map((n) => ({
    ref: n,
    unit_id: `sess-00${n}`,
    category_id: "a",
    title: `Example title ${n}`,
    // The built-in engine sums a highlight up by its title.
    summary: n === 4 ? `Example title ${n}` : `Summary ${n}`,
    reason: `Picked because of reason ${n}`,
    quote: `Quote number ${n}`,
  })),
};

const renderCited = ({ hub = true, unit = "sessions" } = {}) => {
  const report = {
    unit,
    runId: "run-1",
    categoriesById: new Map([["a", { id: "a", name: "Refunds" }]]),
    colorOf: () => undefined,
    refIndex: buildRefIndex(SUMMARY),
    previews: buildPreviewIndex(SUMMARY),
    openExample: vi.fn(),
  };
  const tree = (
    <ThemeProvider theme={theme}>
      <ReportProvider value={report}>
        <CitedText
          text="Refunds loop. #1 #2 #3 #4 #5 #6"
          hiddenRefs={new Set([5, 6])}
          moreRefs={[5, 6]}
          component="p"
        />
      </ReportProvider>
    </ThemeProvider>
  );
  render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {tree}
      </InsightsHubContext.Provider>
    ) : (
      tree
    ),
  );
  return report;
};

afterEach(() => {
  vi.clearAllMocks();
});

describe("a citation chip in the hub", () => {
  it("names the cited session by its ID on hover", () => {
    renderCited();
    fireEvent.focus(screen.getByRole("button", { name: "Open example 1" }));
    // The popper and the card inside it are both tooltips.
    const [card] = screen.getAllByRole("tooltip");
    expect(within(card).getByText("sess-001")).toBeInTheDocument();
    expect(
      within(card).getByText("Quote number 1", { exact: false }),
    ).toBeInTheDocument();
    expect(
      within(card).getByText("Click to open this conversation"),
    ).toBeInTheDocument();
  });

  it("says the title once when the example is summed up by it", () => {
    renderCited();
    fireEvent.focus(screen.getByRole("button", { name: "Open example 4" }));
    const [card] = screen.getAllByRole("tooltip");
    expect(within(card).getAllByText("Example title 4")).toHaveLength(1);
  });

  it("keeps the Observe card as it was", () => {
    renderCited({ hub: false });
    fireEvent.focus(screen.getByRole("button", { name: "Open example 1" }));
    const [card] = screen.getAllByRole("tooltip");
    expect(within(card).queryByText("sess-001")).toBeNull();
    expect(
      within(card).getByText("Click to open the example"),
    ).toBeInTheDocument();
  });

  it("opens More cited conversations from +N, and the one picked", () => {
    const report = renderCited();
    const more = screen.getByRole("button", {
      name: "2 more cited conversations",
    });
    expect(more).toHaveTextContent("+2");
    fireEvent.click(more);
    const menu = screen.getByRole("menu", { name: "More cited conversations" });
    expect(
      within(menu).getByText("More cited conversations"),
    ).toBeInTheDocument();
    const items = within(menu).getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "#5Quote number 5",
      "#6Quote number 6",
    ]);
    fireEvent.click(items[1]);
    expect(report.openExample).toHaveBeenCalledWith("sess-006");
    // The folded chips stay folded: the menu holds them.
    expect(screen.queryByRole("button", { name: "Open example 6" })).toBeNull();
  });

  it("calls the cited units by their own word off sessions", () => {
    expect(citedNoun("sessions")).toEqual({
      one: "conversation",
      many: "conversations",
    });
    expect(citedNoun("traces")).toEqual({ one: "trace", many: "traces" });
    expect(citedNoun("users")).toEqual({ one: "user", many: "users" });
  });
});
