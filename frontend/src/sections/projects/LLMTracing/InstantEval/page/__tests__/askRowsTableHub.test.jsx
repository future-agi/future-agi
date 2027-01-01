import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import AskRowsTable from "../AskRowsTable";
import { HUB_FIRST_ROWS, HUB_MORE_ROWS, answerReason } from "../askFormat";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });
const QUESTION = {
  configId: "q1",
  question: "Did the assistant resolve the customer's issue?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const HUB = {
  inHub: true,
  projectId: "project-1",
  hasReports: true,
  setProject: () => {},
};

const row = (i, answer = "No") => ({
  id: `s${i}`,
  time: "2026-10-13T14:00:00Z",
  user_id: `user-${i}`,
  excerpt: `Where is my order ${i}?`,
  facets: {},
  answers: {
    q1: {
      answer,
      confidence: 0.9,
      status: "completed",
      explanation:
        "The agent said it was done while the tool result said pending. More detail follows. And more.",
    },
  },
});

function renderTable({ hub = true, records, ...props } = {}) {
  const onLoadMore = vi.fn();
  const onClearFilter = vi.fn();
  const table = (
    <ThemeProvider theme={theme}>
      <AskRowsTable
        records={records || Array.from({ length: 50 }, (_, i) => row(i))}
        questions={[QUESTION]}
        unit="sessions"
        onOpen={vi.fn()}
        total={120}
        runTotal={120}
        hasMore
        onLoadMore={onLoadMore}
        onClearFilter={onClearFilter}
        {...props}
      />
    </ThemeProvider>
  );
  render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {table}
      </InsightsHubContext.Provider>
    ) : (
      table
    ),
  );
  return { onLoadMore, onClearFilter };
}

function bodyRows() {
  const region = screen.getByRole("region", { name: "Sessions asked about" });
  return within(region).getAllByRole("row").slice(1);
}

describe("Jev's reason", () => {
  it("keeps the first two sentences of the explanation", () => {
    expect(answerReason(row(1), "q1")).toBe(
      "The agent said it was done while the tool result said pending. More detail follows.",
    );
    expect(answerReason({ answers: {} }, "q1")).toBe("");
  });
});

describe("the answers table inside the hub", () => {
  it("names its columns as the design does and starts with ten rows", () => {
    renderTable();
    const region = screen.getByRole("region", { name: "Sessions asked about" });
    expect(
      within(region).getByRole("heading", { name: "Answers" }),
    ).toBeInTheDocument();
    ["Time", "User", "First message", "Answer"].forEach((name) =>
      expect(
        within(region).getByRole("columnheader", { name }),
      ).toBeInTheDocument(),
    );
    expect(bodyRows()).toHaveLength(HUB_FIRST_ROWS);
  });

  it("shows 25 more a click and reads the next page once it runs out", () => {
    const { onLoadMore } = renderTable();
    fireEvent.click(screen.getByRole("button", { name: /^Show 25 more/ }));
    expect(bodyRows()).toHaveLength(HUB_FIRST_ROWS + HUB_MORE_ROWS);
    expect(onLoadMore).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /^Show 25 more/ }));
    // 60 rows wanted, 50 loaded: the next page is read.
    expect(bodyRows()).toHaveLength(50);
    expect(onLoadMore).toHaveBeenCalledTimes(1);
  });

  it("gives Jev's reason when an answer is hovered", async () => {
    renderTable();
    const [first] = bodyRows();
    fireEvent.mouseOver(within(first).getByText("No"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Why Jev answered this: The agent said it was done while the tool result said pending.",
    );
  });

  it("names the filter and clears it with Show all", () => {
    const { onClearFilter } = renderTable({ filterLabel: "No · Resolved?" });
    expect(
      screen.getByText(/120 of 120 sessions · No · Resolved\?/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(onClearFilter).toHaveBeenCalledTimes(1);
  });

  // The last selection's count is not the new one's: until its rows land the
  // header says it is counting, with the filter it counts.
  it("says it is counting while a new selection's rows are read", () => {
    renderTable({ filterLabel: "No · Resolved?", counting: true });
    expect(
      screen.getByText(/Counting sessions… · No · Resolved\?/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/120 of 120 sessions/)).toBeNull();
  });
});

describe("the answers table on Observe", () => {
  it("keeps its 50-row pages, its column names and its filter chip", () => {
    renderTable({ hub: false, filterLabel: "No · Resolved?" });
    expect(bodyRows()).toHaveLength(50);
    expect(
      screen.getByRole("columnheader", { name: "When" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Answers" })).toBeNull();
  });
});
